#!/usr/bin/env python3

from __future__ import annotations

import sys

if (sys.version_info.major, sys.version_info.minor) < (3, 12):
    print("Python 3.12 or higher is needed", file=sys.stderr)
    sys.exit(1)

if len(sys.argv) >= 2 and (sys.argv[1] == "--version" or sys.argv[1] == "-v"):
    import importlib.metadata
    try:
        print(importlib.metadata.version("risset"))
    except importlib.metadata.PackageNotFoundError:
        print("risset (version unknown, package metadata not found)", file=sys.stderr)
    sys.exit(0)

import argparse
import atexit
import fnmatch
import glob
import inspect as _inspect
import json
import os
import platform
import posixpath
import re
import shutil
import stat
import subprocess
import tempfile
import textwrap
import time
import urllib.parse
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from typing import Any, Callable

    from getcsound import CsoundInstallation


class PlatformNotSupportedError(Exception):
    """Raised when the current platform is not supported"""


class SchemaError(Exception):
    """An entity (a dict, a json file) does not fulfill the needed schema"""


class ParseError(Exception):
    """Parse error in a manifest file"""


class Csound6BinaryError(ParseError):
    """A binary/plugin is only available for csound 6, which is no longer supported"""


def _subproc_call(args: list[str] | str, shell: bool | None = None):
    if shell is None:
        shell = isinstance(args, str)
    _debug(f"Calling subprocess with shell={shell}: {args}")
    return subprocess.call(args, shell=shell)


def _data_dir_for_platform() -> Path:
    """
    Returns the data directory for the given platform
    """
    platform = sys.platform
    if platform == 'linux':
        if 'FLATPAK_ID' in os.environ:
            xdghome = os.environ.get("XDG_DATA_HOME")
            if not xdghome:
                raise OSError("FLATPAK_ID is set but XDG_DATA_HOME is not defined")
            return Path(xdghome)
        return Path("~/.local/share").expanduser()
    elif platform == 'darwin':
        return Path("~/Library/Application Support").expanduser()
    elif platform == 'win32':
        localappdata = os.environ.get("LOCALAPPDATA")
        if localappdata:
            return Path(localappdata)
        return Path.home() / "AppData" / "Local"
    else:
        raise PlatformNotSupportedError(f"Platform unknown: {platform}")


INDEX_GIT_REPOSITORY = "https://github.com/csound-plugins/risset-data"
RISSET_ROOT = _data_dir_for_platform() / "risset"
RISSET_DATAREPO_LOCALPATH = RISSET_ROOT / "risset-data"
RISSET_GENERATED_DOCS = RISSET_ROOT / "man"
RISSET_CLONES_PATH = RISSET_ROOT / "clones"
RISSET_ASSETS_PATH = RISSET_ROOT / "assets"
RISSET_OPCODESXML = RISSET_ROOT / "opcodes.xml"
_MANPAGES_CACHE_DIR = RISSET_ROOT / "manpage-cache"

UNKNOWN_VERSION = "Unknown"


_supported_platforms = {
    'macos-x86_64',
    'linux-x86_64',
    'windows-x86_64',
    'macos-arm64',
    'linux-arm64'
}


_UNSET = object()


def _macos_remove_quarantine(path: Path) -> None:
    """
    Remove the com.apple.quarantine extended attribute from the given file
    (and from the containing folder, which Gatekeeper also checks).

    Gatekeeper refuses to load quarantined, non-notarized code. This
    attribute is set by macOS on files downloaded from the internet, and
    clearing it is required for csound to be able to dlopen a plugin.
    """
    xattr = shutil.which('xattr')
    if not xattr:
        return
    for target in (path, path.parent):
        _subproc_call([xattr, '-dr', 'com.apple.quarantine', target.as_posix()])


def macos_codesign(dylibpaths: list[str], signature='-') -> None:
    """
    Clear quarantine attributes and code-sign the given library binaries

    Entitlements are deliberately NOT applied: the kernel only enforces
    entitlements on the main executable of a process, so entitlements
    embedded in a dylib loaded via dlopen (e.g.
    com.apple.security.cs.disable-library-validation) are ignored. What
    matters is that the plugin be validly signed and not quarantined.

    Args:
        dylibpaths: a list of paths to codesign
        signature: the signature used. '-' indicates to sign it locally (ad-hoc)
    """
    if not shutil.which('codesign'):
        raise RuntimeError("Could not find the binary 'codesign' in the path")
    for dylibpath in dylibpaths:
        _macos_remove_quarantine(Path(dylibpath))
        # Some plugin binaries ship with a legacy or malformed code signature
        # (for example, a bare CodeDirectory blob instead of an embedded
        # signature superblob). Re-signing such a file with plain
        # `codesign --force --sign -` can silently produce a new signature that
        # codesign itself cannot read back, which makes `codesign --verify`
        # fail with "No such process". Strip any existing signature first so
        # that we always sign from a clean slate.
        _subproc_call(['codesign', '--force', '--remove-signature', dylibpath])
        ret = _subproc_call(['codesign', '--force', '--sign', signature, dylibpath])
        if ret != 0:
            raise RuntimeError(f"Code signing failed for '{dylibpath}' (exit code {ret})")
        _debug("Verifying code signing")
        _subproc_call(['codesign', '--display', '--verbose', dylibpath])


def _normalize_platform(s: str) -> str:
    """
    Normalizes platform definition as used in risset.json

    Handles the case where, for compatibility reasons, the
    architecture might be missing, so this function resolves,
    for example, 'windows' to 'windows-x86_64'.

    'linux' and 'windows' resolve to 'linux-x86_64' and 'windows-x86_64',
    'macos' resolves to 'macos-arm64'

    Otherwise the platform definition should consist of a pair <os>-<arch>,
    like "macos-arm64" or "linux-x86_64"

    Returns:
        the normalized platform or an empty string if the given
        value is not a valid platform

    """
    if s in ('windows', 'linux'):
        s += '-x86_64'
    elif s == 'macos':
        s += '-arm64'

    return s if s in _supported_platforms else ''


def _platform_architecture() -> str:
    """
    Returns the architecture for this platform

    The architecture is one of 'x86_64' (intel, 64bits),
    'x86' (intel, 32bits), 'arm64' (arm 64bits) or 'arm32' (arm 32bits)
    """
    machine = platform.machine().lower()
    # Avoid platform.architecture(), which may spawn a `file` subprocess.
    bits = "64bit" if sys.maxsize > 2**32 else "32bit"
    if machine in ('arm64', 'aarch64'):
        return 'arm64'
    if machine.startswith(('armv7', 'armv6')) or machine in ('arm', 'arm32'):
        if bits == '64bit':
            return 'arm64'
        return 'arm32'
    if machine in ('x86_64', 'amd64', 'intel64', 'x64', 'em64t'):
        return 'x86_64'
    if machine in ('i386', 'i486', 'i586', 'i686', 'x86'):
        if bits == '64bit':
            return 'x86_64'
        return 'x86'

    raise RuntimeError(f"** Architecture not supported (machine='{machine}', {bits=})")


# Patterns used to determine the Csound version from an installation without
# loading the library. Csound's build defines APIVERSION as "<major>.<minor>"
# and uses it for the library soname (Linux), the framework version (macOS) and
# the default plugin directory.
_SO_VERSION_RE = re.compile(r'\.so\.(\d+)\.(\d+)(?:\.\d+)?$')
_FRAMEWORK_VERSION_RE = re.compile(r'[/\\]Versions[/\\](\d+)\.(\d+)(?:\.\d+)?(?:[/\\]|$)')
_PLUGIN_DIR_VERSION_RES = (
    re.compile(r'csound[/\\](\d+)\.(\d+)[/\\]plugins'),
    re.compile(r'[/\\]plugins(?:64)?-(\d+)\.(\d+)(?:[/\\]|$)'),
)
_EMBEDDED_PLUGIN_DIR_VERSION_RE = re.compile(rb'csound[/\\](\d+)\.(\d+)[/\\]plugins')
# csound7_64.dll carries the major version; the legacy name csound64.dll does
# not (and is used by both csound 6 and some csound 7 builds)
_WIN_CSOUND_DLL_RE = re.compile(r'^csound(\d+)_64\.dll$', re.IGNORECASE)

# The host application can set this when risset cannot locate or load the
# library itself (e.g. Csound embedded inside another application)
LIBCSOUND_VERSION_ENV = "LIBCSOUND_VERSION"
_LIBCSOUND_VERSION_ENV_RE = re.compile(r'(\d+)(?:\.(\d+))?(?:\.[0-9]+)*')


def _csoundlib_version_from_env() -> tuple[int, int] | None:
    """
    Determine the csound version from the environment

    When Csound is embedded in another application (for example CsoundQt) the
    host process can communicate with, and knows the version of, the Csound
    library, while risset cannot find it. In that case the host sets
    ``LIBCSOUND_VERSION`` and risset uses it instead of trying to locate or
    query the library.

    The value is a version string, ``<major>[.<minor>[.<patch>...]]`` (for
    example ``7.0`` or ``7.0.2``). The patch component is ignored. An empty
    value is treated as unset.

    Returns:
        the version as (major: int, minor: int) tuple, or None if the
        variable is not set

    Raises:
        ImportError: if the variable is set but cannot be parsed
    """
    raw = os.environ.get(LIBCSOUND_VERSION_ENV)
    if raw is None or not raw.strip():
        return None

    text = raw.strip()
    match = _LIBCSOUND_VERSION_ENV_RE.fullmatch(text)
    if match is None:
        raise ImportError(
            f"Invalid {LIBCSOUND_VERSION_ENV} value '{raw}'. Expected a "
            f"Csound version like '7.0'"
        )
    major = int(match.group(1))
    minor = int(match.group(2)) if match.group(2) is not None else 0
    return major, minor


def _csoundlib_version_from_path(installation: CsoundInstallation) -> tuple[int, int] | None:
    """
    Determine the csound version without loading the library

    The Csound build encodes the version as ``<major>.<minor>`` in the
    platform-specific installation metadata:

    * Linux: the library soname (``libcsound64.so.7.0``)
    * macOS: the framework version directory
      (``CsoundLib64.framework/Versions/7.0/CsoundLib64``)
    * Windows: the DLL name only carries the major version
      (``csound7_64.dll``); the full version can be read from the default
      plugin directory string embedded in the DLL

    The plugin directory is checked as well, since it also carries the
    version (``.../csound/7.0/plugins64``, ``.../plugins64-7.0``).

    This makes it possible to query the version when ``ctypes`` (and
    therefore libffi) is not available.

    Returns:
        the version as (major: int, minor: int) tuple, or None if the
        version could not be determined
    """
    libpath = Path(installation.libpath)
    candidates = [libpath.as_posix()]
    if installation.plugindir is not None:
        candidates.append(Path(installation.plugindir).as_posix())

    for text in candidates:
        for regex in (_SO_VERSION_RE, _FRAMEWORK_VERSION_RE):
            match = regex.search(text)
            if match is not None:
                return int(match.group(1)), int(match.group(2))
        for regex in _PLUGIN_DIR_VERSION_RES:
            match = regex.search(text)
            if match is not None:
                return int(match.group(1)), int(match.group(2))

    # The library names its default plugin directory
    # (e.g. "csound/7.0/plugins64"), which encodes the full version
    try:
        data = libpath.read_bytes()
    except OSError:
        data = b''
    match = _EMBEDDED_PLUGIN_DIR_VERSION_RE.search(data)
    if match is not None:
        return int(match.group(1)), int(match.group(2))

    # On Windows the DLL name only encodes the major version
    match = _WIN_CSOUND_DLL_RE.match(libpath.name)
    if match is not None:
        return int(match.group(1)), 0
    return None


def _csoundlib_version() -> tuple[int, int]:
    """
    Returns a tuple (major, minor) using the csound api

    ``LIBCSOUND_VERSION`` takes precedence over everything else: it allows an
    application embedding Csound (and knowing its version) to provide it when
    risset cannot find the library itself
    (see :func:`_csoundlib_version_from_env`).

    Otherwise the Csound installation is located with :mod:`getcsound` (which
    honors ``LIBCSOUNDPATH``) and its shared library is queried through
    ``ctypes``, so no Python binding to Csound is needed.

    If ``ctypes`` cannot be imported (it needs libffi), the version is
    determined from the installation metadata instead
    (see :func:`_csoundlib_version_from_path`), so that a broken libffi does
    not hide an otherwise usable Csound installation.

    Returns:
        the version as (major: int, minor: int) tuple.

    Raises:
        OSError: if the Csound shared library could not be loaded
        ImportError: if the version could not be determined (for example
            because libffi is unavailable and the installation carries no
            version information), or if ``LIBCSOUND_VERSION`` is invalid
    """
    version = _csoundlib_version_from_env()
    if version is not None:
        _debug(f"Using Csound {version[0]}.{version[1]} from "
               f"{LIBCSOUND_VERSION_ENV}")
    else:
        from getcsound import find_csound

        installation = find_csound()
        if installation is None:
            raise ImportError("Csound was not found")

        # Expose the installation to the rest of the process through
        # LIBCSOUNDPATH/OPCODE7DIR64. On Windows this also adds Csound's bin
        # directory to PATH, which is needed to load its dependencies.
        installation.update_environ()

        try:
            import ctypes
        except ImportError as e:
            # ctypes needs libffi; if that is missing we can still tell the
            # version from the installation itself
            version = _csoundlib_version_from_path(installation)
            if version is None:
                raise ImportError(
                    f"ctypes is not available ({e}) and the Csound version could "
                    f"not be determined from '{installation.libpath}'"
                ) from e
            _debug(f"ctypes is not available ({e}); using Csound "
                   f"{version[0]}.{version[1]} from the installation path")
        else:
            try:
                dll = ctypes.CDLL(str(installation.libpath))
                dll.csoundGetVersion.restype = ctypes.c_int32
                versionid = dll.csoundGetVersion()
            except OSError as e:
                raise OSError(f"Could not load the Csound library from "
                              f"'{installation.libpath}': {e}") from e
            major = versionid // 1000
            minor = (versionid - major*1000) // 10
            version = (major, minor)

    major, minor = version
    if major < 7:
        raise ImportError(
            f"Csound 6 is no longer supported by risset (found Csound "
            f"{major}.{minor}). Install Csound 7 or later."
        )
    return major, minor


class _Session:
    """
    Simgleton class to hold information about the session

    This class keeps track of downloaded files, cloned repos, etc.
    """
    instance: _Session | None = None

    def __new__(cls, *args, **kwargs):
        if _Session.instance is not None:
            return _Session.instance

        instance = super().__new__(cls, *args, **kwargs)
        _Session.instance = instance
        return instance

    def __init__(self, debug=False):
        self.downloaded_files: dict[str, Path] = {}
        self.cloned_repos: dict[str, Path] = {}
        self.git_toplevels: dict[str, Path | None] = {}
        self.sparse_checkouts: dict[str, set[str] | None] = {}
        try:
            self.platform: str = {
                'linux': 'linux',
                'darwin': 'macos',
                'win32': 'windows'
            }[sys.platform]
        except KeyError:
            raise PlatformNotSupportedError(f"Platform not supported: {sys.platform}")

        self.architecture = _platform_architecture()
        """The current architecture"""

        self.platformid = self._platform_id()
        """The pair <os>-<arch> (linux-x86_64, windows-x86_64, macos-arm64, etc"""

        self.debug = debug

        self.stop_on_errors = True

        self.cache = {}

        self.no_color = False
        """True if color output is disabled"""

        self.csound_error: str = ''
        """Error message if csound could not be found"""

        self._csound_version_tuple: tuple[int, int] | None = None

        self._csound_error_reported = False
        """True once the 'csound not installed' message has been printed"""

        self._temp_root: Path | None = None
        """Process-wide temporary folder for extracted artifacts (created lazily)"""

    def temp_root(self) -> Path:
        """
        Return a process-wide temporary folder for extracted artifacts.

        The folder is created lazily and removed at interpreter exit. When
        running with --debug it is kept so that the extracted files can be
        inspected.
        """
        if self._temp_root is None:
            root = Path(tempfile.mkdtemp(prefix="risset-tmp-"))
            self._temp_root = root

            def _cleanup(path: Path = root) -> None:
                if self.debug:
                    _debug(f"Keeping temporary folder for inspection: {path}")
                    return
                _rm_dir(path)

            atexit.register(_cleanup)
        return self._temp_root

    def csound_found(self) -> bool:
        """
        True if csound was found
        """
        _ = self.csound_version_tuple  # force calculation
        return not bool(self.csound_error)

    @staticmethod
    def _get_csound_version_tuple() -> tuple[int, int, str]:
        # The idea is that risset should always work, so if
        try:
            major, minor = _csoundlib_version()
            msg = ''
        except OSError as e:
            major, minor = 7, 0
            msg = f"csound not found: {e}"
        except ImportError as e:
            major, minor = 7, 0
            msg = f"Could not determine the csound version: {e}"
        return major, minor, msg

    @property
    def csound_version(self) -> int:
        major, minor = self.csound_version_tuple
        return major * 1000 + minor * 10

    @property
    def csound_version_tuple(self) -> tuple[int, int]:
        if self._csound_version_tuple is None:
            major, minor, errormsg = self._get_csound_version_tuple()
            if errormsg:
                self.csound_error = errormsg
                _debug(errormsg)
                # Surface the problem once, even without --debug: the version
                # is queried repeatedly, so do not spam the user.
                if not self._csound_error_reported:
                    _errormsg("Csound not installed. It can be installed via 'risset csound install'")
                    self._csound_error_reported = True
                # Do not cache the fallback so a later install in the same
                # process is picked up on retry
                return (major, minor)
            self._csound_version_tuple = (major, minor)
            self.csound_error = ''
            self._csound_error_reported = False
            return major, minor
        return self._csound_version_tuple

    def __repr__(self) -> str:
        return (f"Session(debug={self.debug}, csound_version_tuple={self.csound_version_tuple}, "
                f"platformid={self.platformid}, cache={self.cache}, "
                f"downloaded_files={self.downloaded_files})")

    def _platform_id(self) -> str:
        """
        Returns one of 'linux', 'windows', 'macos' (intel x86_64) or their 'arm64' variant:
        'macos-arm64', 'linux-arm64', etc.
        """
        return f'{self.platform}-{self.architecture}'


_session = _Session()


@dataclass
class _VersionRange:
    minversion: int
    maxversion: int
    includemin: bool = True
    includemax: bool = False

    def __post_init__(self):
        if not isinstance(self.minversion, int):
            raise ValueError(f"Invalid minversion: {self.minversion}")
        if not isinstance(self.maxversion, int):
            raise ValueError(f"Invalid maxversion: {self.maxversion}")

    def supports_csound7(self) -> bool:
        """
        Returns True if this range includes at least one csound >= 7.0 version

        Binary definitions which do not support csound 7 (i.e. csound 6 only)
        are ignored altogether.
        """
        maxversion = self.maxversion or 99999
        return maxversion > 7000 or (maxversion == 7000 and self.includemax)

    def contains(self, versionid: int) -> bool:
        """
        Returns True if version is contained within this version range

        Args:
            version: a version id, where version id is ``int(major.minor * 1000)``

        Returns:
            True if *version* is within this range

        Example
        -------

            >>> v = _VersionRange(minversion=7000, maxversion=8000, includemin=True, includemax=False)
            >>> v.contains(7010)
            True
            >>> v.contains(8000)
            False
        """
        if not isinstance(versionid, int) or versionid < 7000:
            raise ValueError(f"Invalid versionid, got {versionid}")
        a = versionid > self.minversion if not self.includemin else versionid >= self.minversion
        maxversion = self.maxversion or 99999
        b = versionid < maxversion if not self.includemax else versionid <= maxversion
        return a and b


def _termsize(width=80, height=25) -> tuple[int, int]:
    if not sys.stdout.isatty():
        return width, height

    try:
        t = os.get_terminal_size()
        return t.columns, t.lines
    except Exception:
        _debug(f"Could not determine terminal size, using default values {width=}, {height=}")
        return width, height


def _version_to_versionid(versionstr: str) -> int:
    try:
        if '.' not in versionstr:
            return int(versionstr)
        majors, minors = versionstr.split('.', maxsplit=1)
        patch = 0
        if '.' in minors:
            minors, patchs = minors.split('.', maxsplit=1)
            patch = int(patchs)
            if not 0 <= patch < 10:
                raise ValueError(f"Could not parse version '{versionstr}': patch out of range")
        versionid = int(majors) * 1000 + int(minors) * 10 + patch
    except ValueError:
        raise ParseError(f"Could not parse version '{versionstr}'")
    return versionid


def _parse_version(versionstr: str) -> _VersionRange:
    versionstr = versionstr.replace(' ', '')
    if versionstr.startswith("=="):
        exactversionstr = versionstr[2:]
        versionid = _version_to_versionid(exactversionstr)
        return _VersionRange(minversion=versionid, maxversion=versionid, includemin=True, includemax=True)

    parts = re.split(r"(>=|<=|>|<)", versionstr)
    parts = [p for p in parts if p]
    if len(parts) % 2 != 0:
        raise ParseError(f"Could not parse version range: {versionstr}, parts: {parts}")
    minversion = 7000
    maxversion = 99999
    includemax = True
    includemin = False
    for op, version in zip(parts[::2], parts[1::2]):
        if op not in ('<', '>', '<=', '>='):
            raise ParseError(f"Could not parse version range: {versionstr}, operator {op} not supported")
        if op[0] == '<':
            maxversion = _version_to_versionid(version)
            includemax = op[-1] == '='
        elif op[0] == '>':
            minversion = _version_to_versionid(version)
            includemin = op[-1] == '='
        else:
            raise ParseError(f"Could not parse version range: {versionstr}, operator {op} not supported")
    return _VersionRange(minversion=minversion, maxversion=maxversion, includemin=includemin, includemax=includemax)


def _abbrev(s: str, maxlen: int) -> str:
    """Abbreviate string"""
    if maxlen <= 18:
        raise ValueError(f"maxlen must be > 18, got {maxlen}")
    lens = len(s)
    if lens < maxlen:
        return s
    rightlen = min(8, lens // 5)
    return f"{s[:lens - rightlen - 1]}…{s[-rightlen:]}"


def _is_git_repo(path: str | Path) -> bool:
    """
    If `path` a valid git repo?
    """
    # via https://remarkablemark.org/blog/2020/06/05/check-git-repository/
    if isinstance(path, Path):
        path = path.as_posix()
    try:
        out = subprocess.check_output(["git", "-C", path, "rev-parse", "--is-inside-work-tree"],
                                      stderr=subprocess.DEVNULL).decode("utf-8").strip()
    except (subprocess.CalledProcessError, FileNotFoundError, OSError):
        return False
    return out == "true"


def _git_reponame(url: str) -> str:
    """
    Returns the name fo the git repository given as url

    =======================================  =======
    url                                      name
    =======================================  =======
    https://github.com/user/foo.git          foo
    https://gitlab.com/baz/bar.git           bar
    =======================================  =======
    """
    parts = url.split("/")
    if not parts[-1].endswith(".git"):
        raise ValueError(f"A git url should always end in '.git': {url}")
    return parts[-1].rsplit(".", maxsplit=1)[0]


def _is_git_url(url: str) -> bool:
    """
    Is `url` an url to a git repo?
    """
    return _is_url(url) and url.endswith(".git")


def _debug(*msgs, ljust=20) -> None:
    """ Print debug info only if debugging is turned on """
    if _session.debug:
        caller = _abbrev(_inspect.stack()[1][3], ljust)
        print(f"DEBUG:{caller.ljust(ljust)}:", *msgs, file=sys.stderr)


def _errormsg(msg: str) -> None:
    """ Print error message """
    lines = msg.splitlines()
    print(_colorize("** Error:", 'brightred', file=sys.stderr), lines[0], file=sys.stderr)
    for line in lines[1:]:
        print("         ", line, file=sys.stderr)


def _info(*msgs: str) -> None:
    print(_colorize(" ".join(msgs), 'cyan', file=sys.stderr), file=sys.stderr)


def _colorize(msg: str, style: str = "", file=None) -> str:
    """
    Format `msg` with an ANSI style, if the output stream is a terminal

    `style` is an attribute string as used by `pygments.console.ansiformat`,
    e.g. 'bold', 'brightred', 'underline', 'green'

    `file` is the stream the message will be written to (defaults to stdout).
    The message is returned unmodified if that stream is not a terminal, if
    the NO_COLOR environment variable is set or if the --no-color
    command line flag was given
    """
    if not style or 'NO_COLOR' in os.environ or _session.no_color:
        return msg
    stream = file if file is not None else sys.stdout
    if not stream.isatty():
        return msg
    from pygments.console import ansiformat
    return ansiformat(style, msg)


class ErrorMsg(str):
    pass


@dataclass
class Asset:
    """
    An Asset describes any file/files distributed alongside a plugin

    The use case is for data files which are needed by a plugin at runtime

    Attribs:
        source: the source where to get the assets from. It can be a url to a git repository,
            the direct url to a downloadable file/zip file or the path to a local
            folder
        patterns: the paths to extract from the source (if needed). Each item can be either
            a path relative to the root of the git or zip file, or a glob pattern. In the
            case where the url points to a concrete file (not a zip or a git repo), this
            attributes should be empty
        platform: if given, the platform for which this assets are valid (in the case
            of binaries of some kind)
        name: the name of the asset (optional)
    """
    source: str
    """the url where to download the assets from"""

    patterns: list[str]
    """the paths to extract from the url (if needed). It can be a glob pattern"""

    platform: str = 'all'
    """the platform for which this assets are valid"""

    name: str = ''

    def __post_init__(self):
        if not self.source:
            raise ValueError("Asset source is empty")

    def identifier(self) -> str:
        if self.name:
            return self.name
        if self.patterns:
            return f"{self.source}::{','.join(str(patt) for patt in self.patterns)}"
        return self.source

    def local_path(self) -> Path:
        if not self.source:
            raise ValueError("Asset source is empty")
        if _is_url(self.source):
            if _is_git_url(self.source):
                patterns = _asset_sparse_patterns(self.patterns)
                return _git_local_path(self.source, sparse_paths=patterns or None)
            else:
                _debug(f"Downloading url {self.source}")
                return _download_file(self.source)
        else:
            # it is a path, check that it exists
            source = Path(self.source)
            if not source.exists():
                raise OSError(f"Asset source does not exist: {source}")
            return source

    def retrieve(self) -> list[Path]:
        """
        Download and resolve all files, if needed

        Returns:
            a (possibly empty) list of local paths which belong to this asset.
            In the case of an asset referring to a file within a zip, the
            files are extracted to a temp dir and a path to that temp dir
            is returned
        """
        if not self.source or (not _is_url(self.source) and not os.path.isabs(self.source)):
            raise ValueError(f"Source should be either a url or an absolute path: {self.source}")
        # If the asset lives in a sparse checkout, make sure the patterns are
        # checked out before asking whether the source is a directory/file.
        if not _is_url(self.source):
            source = Path(self.source)
            repo = _git_toplevel(source)
            if repo is not None:
                base = _relative_to_clone(repo, source) or ''
                _git_sparse_add(repo, _asset_sparse_patterns(self.patterns, base))
        # self.url is either a git repo or a url pointing to a file
        root = self.local_path()
        if root.is_dir():
            if not _is_git_repo(root):
                raise RuntimeError(f"Asset source dir is not a git repository: {root}")
            _git_update(root)
            collected_assets: list[Path] = []
            rootresolved = root.resolve()
            for pattern in self.patterns:
                if not pattern or Path(pattern).is_absolute() or ".." in Path(pattern).parts:
                    raise ValueError(f"Refusing absolute/escaping asset pattern: {pattern!r}")
                matchedfiles = glob.glob((root / pattern).as_posix())
                for m in matchedfiles:
                    resolved = Path(m).resolve()
                    if not resolved.is_relative_to(rootresolved):
                        raise RuntimeError(f"Asset pattern {pattern!r} escapes the repository")
                    collected_assets.append(Path(m))
            return collected_assets
        elif root.suffix == '.zip':
            _debug(f"Extracting {self.patterns} from {root}")
            outfiles = _zip_extract(root, self.patterns)
            _debug(f"Extracted {outfiles} from {root}")
            return outfiles
        else:
            # root is a file
            return [root]


@dataclass
class Binary:
    """
    A Binary describes a plugin binary

    Attribs:
        platform: the platform/architecture for which this binary is built. Possible platforms:
            'linux' (x86_64), 'windows' (windows 64 bits), 'macos' (x86_64)
        url: either a http link to a binary/.zip file, or empty if the plugin's location is relative to the
            manifest definition
        build_platform: the platform this binary was built with. Might serve as an orientation for
            users regarding the compatibility of the binary. It can be anything but expected values
            might be something like "macOS 11.xx.
        extractpath: in the case of using a .zip file as url, the extract path should indicate
            a relative path to the binary within the .zip file structure
        post_install_script: a script to run after the binary has been installed
    """
    platform: str
    """The platform for which this binary was compiled.

    A pair <os>-<arch>, where os is one of linux, windows, macos, and
    arch is one of 'x86_64', 'arm64'. See _supported_platforms for an
    up-to-date list"""

    url: str
    """The url of the binary (can be a zip file)"""

    csound_version: str
    """The version range for which this binary is valid (can be of the form >=P.q<X.y)"""

    extractpath: str = ''
    """In the case of the url being an archive, this indicates the relative path of the binary within that archive"""

    build_platform: str = ''
    """If known, the platform under which this binary was built. This can be anything, it is just informative"""

    post_install_script: str = ''
    """A script to run after installation"""

    _csound_version_range: _VersionRange | None = None

    def __post_init__(self):
        platform = _normalize_platform(self.platform)
        if not platform:
            raise ValueError(f"Invalid platform '{self.platform}', expected one of {_supported_platforms}")
        self.platform = platform

    def csound_version_range(self) -> _VersionRange:
        if self._csound_version_range is None:
            self._csound_version_range = _parse_version(self.csound_version)
        return self._csound_version_range

    def matches_versionid(self, versionid: int) -> bool:
        """
        Does this binary apply to the  given versionid?

        Returns:
            True if the versionid is contained within the version range of this binary
        """
        if not isinstance(versionid, int) or versionid < 7000:
            raise ValueError(f"Invalid versionid: {versionid}")
        return self.csound_version_range().contains(versionid)

    def binary_filename(self) -> str:
        """
        The filename of the binary
        """
        if not self.url.endswith('.zip'):
            return os.path.split(self.url)[1]
        else:
            if not self.extractpath:
                raise ValueError("zip binary is missing 'extractpath'")
            return os.path.split(self.extractpath)[1]


@dataclass
class ManPage:
    syntaxes: list[str]
    abstract: str
    syntax_error: str = ''
    is_gen: bool = False
    example: str = ''


@dataclass
class IndexItem:
    """
    An  entry in the risset index

    Attribs:
        name: the name of the entity
        url: the url of the git repository
        path: the relative path within the repository to the risset.json file.
    """
    name: str
    url: str
    path: str = ''

    def manifest_path(self) -> Path:
        localpath = _git_local_path(self.url,
                                    sparse_paths=[_manifest_sparse_pattern(self.path)])
        if not localpath.exists():
            raise RuntimeError(f"Cloned repository for {self.name} not found at {localpath}")
        manifest_path = localpath / self.path
        if manifest_path.is_file():
            if manifest_path.suffix != ".json":
                raise SchemaError(f"Manifest for {self.name} should be a .json file: {manifest_path}")
        else:
            manifest_path = manifest_path / "risset.json"
        if not manifest_path.exists():
            raise RuntimeError(f"For plugin {self.name} ({self.url}, cloned at {localpath}"
                               f" the manifest was not found at the expected path: {manifest_path}")
        return manifest_path

    def update(self) -> None:
        path = _git_local_path(self.url)
        _git_update(path)

    def read_definition(self: IndexItem) -> Plugin | None:
        """
        Read the plugin definition pointed by this plugin source

        Returns:
            a Plugin, or None if the plugin defines no binary for csound >= 7

        Raises: PluginDefinitionError if there is an error
        """
        manifest = self.manifest_path()
        if not (manifest.exists() and manifest.suffix == '.json'):
            raise SchemaError(f"Invalid manifest path for {self.name}: {manifest}")
        try:
            plugin = _read_plugindef(manifest.as_posix(), url=self.url,
                                     manifest_relative_path=self.path)
        except Exception as e:
            _errormsg(f"Could not read manifest '{manifest.as_posix()}', error: '{e}'. "
                      f"I will update the index and try again")
            self.update()
            plugin = _read_plugindef(manifest.as_posix(), url=self.url,
                                     manifest_relative_path=self.path)
            if plugin is not None:
                _info("... ok, that worked")
        if plugin is None:
            return None
        plugin.cloned_path = _git_local_path(self.url)
        return plugin


@dataclass
class Plugin:
    """
    Attribs:
        name: name of the plugin
        version: a version for this plugin, for update reasons
        short_description: a short description of the plugin or its opcodes
        binaries: a dict mapping platform to a Binary, like {'windows': Binary(...), 'linux': Binary(...)}
            Possible platforms are: 'linux', 'windows', 'macos', where in each case x86_64 is implied. Other
                platforms, when supported, will be of the form 'linux-arm64' or 'macos-arm64'
        opcodes: a list of opcodes defined in this plugin
        assets: a list of Assets
        author: the author of this plugin
        email: the email of the author
        cloned_path: path to the cloned repository
        doc_folder: the relative path to a folder holding the documentation for each opcode. This folder
            is relative to the manifest. If not provided it defaults to a "doc" folder placed
            besides the manifest
        url: the url of the git repository where this plugin is defined (notice that the binaries can
            be hosted inside this repository or in any other url)
        manifest_relative_path: the subdirectory within the repository where the "risset.json" file is
            placed. If not given, it is assumed that the manifest is placed at the root of the repository
            structure

    {
        "assets": [
            { "url": "...",
              "extractpath": "...",
              "platform": "linux"
            }
        ]
    }
    """
    name: str
    url: str
    version: str
    short_description: str
    binaries: list[Binary]
    opcodes: list[str]
    author: str
    email: str
    cloned_path: Path
    manifest_relative_path: str = ''
    long_description: str = ''
    doc_folder: str = 'doc'
    assets: list[Asset] | None = None
    _resolved_doc_folder: Path | None = field(default=None, init=False, repr=False, compare=False)

    def __post_init__(self):
        if not isinstance(self.binaries, list) or not all(isinstance(b, Binary) for b in self.binaries):
            raise TypeError("Plugin.binaries should be a list of Binary")
        if not isinstance(self.opcodes, list):
            raise TypeError("Plugin.opcodes should be a list")
        if self.assets is not None and not isinstance(self.assets, list):
            raise TypeError("Plugin.assets should be a list or None")

    def __hash__(self):
        return hash((self.name, self.version))

    @property
    def versiontuple(self) -> tuple[int, int, int]:
        if self.version:
            return _version_tuple(self.version)
        return (0, 0, 0)

    def local_manifest_path(self) -> Path:
        """
        The local path to the manifest file of this plugin
        """
        return self.cloned_path / self.manifest_relative_path / "risset.json"

    def manpage(self, opcode: str) -> Path | None:
        """
        Returns the path to the man page for opcode
        """
        markdownfile = opcode + ".md"
        path = self.resolve_doc_folder() / markdownfile
        return path if path.exists() else None

    def resolve_path(self, relpath: Path | str) -> Path:
        """
        Returns the absolute path relative to the manifest path of this plugin

        If the plugin comes from a sparse checkout and the path is not present
        yet, it is checked out on demand before being returned.
        """
        root = self.local_manifest_path().parent
        path = _resolve_path(relpath, root)
        if not path.exists() and self.url:
            rel = _relative_to_clone(self.cloned_path, path)
            if rel is not None:
                _git_sparse_add(self.cloned_path, [rel])
        return path

    def resolve_doc_folder(self) -> Path:
        """
        Resolve the doc folder for this plugin

        A doc folder can be declared in the manifest as a relative path
        to the manifest itself. If not given, it defaults to a 'doc' folder
        besides the manifest
        """
        root = self.local_manifest_path().parent
        cached = self._resolved_doc_folder
        if cached is not None and cached.exists():
            return cached
        doc_folder = _resolve_path(self.doc_folder or "doc", root)
        if not doc_folder.exists() and self.url:
            rel = _relative_to_clone(self.cloned_path, doc_folder)
            if rel is not None:
                _git_sparse_add(self.cloned_path, [rel + '/'])
        if not doc_folder.exists():
            raise OSError(f"No doc folder found (declared as {doc_folder}")
        self._resolved_doc_folder = doc_folder
        return doc_folder

    def find_binary(self, platformid='', csound_version: int = 0
                    ) -> Binary | None:
        """
        Find a binary for the platform and csound versions given / current

        Args:
            platformid: the platform id. If intel x86-64, simply the platform ('macos', 'linux', 'windows'),
                otherwise the platform and architecture ('macos-arm64', 'linux-arm64', ...)
            csound_version: the csound version as int (7.0 = 7000, 7.01 = 7010). This should be
                the version of csound for which the plugin is to be installed. In the plugin definition each
                binary defines a version range for which it is built.

        Returns:
            a Binary which matches the given platform and csound version, or None
            if no match possible
        """

        if not csound_version:
            csound_version = _session.csound_version
        elif not isinstance(csound_version, int) or csound_version < 7000:
            raise ValueError(f"Invalid csound_version: {csound_version}")

        if not platformid:
            platformid = _session.platformid
        else:
            normalized = _normalize_platform(platformid)
            if not normalized:
                _errormsg(f"Platform '{platformid}' is not supported. "
                          f"Supported platforms: {', '.join(sorted(_supported_platforms))}")
                return None
            platformid = normalized

        possible_binaries = [b for b in self.binaries
                             if b.platform == platformid and b.matches_versionid(csound_version)]
        if not possible_binaries:
            _debug(f"Plugin '{self.name}' does not have a binary for platform '{platformid}'. "
                   f"Available platforms: {', '.join(b.platform for b in self.binaries)}")
            return None
        else:
            if len(possible_binaries) > 1:
                _debug(f"Found multiple binaries for {self.name}: {possible_binaries}. Will select the first one")
            return possible_binaries[0]

    def available_binaries(self) -> list[str]:
        return [f"{binary.platform}/csound{binary.csound_version}"
                for binary in self.binaries]


@dataclass
class Opcode:
    name: str
    plugin: str
    syntaxes: list[str] | None = None
    abstract: str = ''
    installed: bool = True
    is_gen: bool = False


@dataclass
class InstalledPluginInfo:
    """
    Information about an installed plugin

    Attribs:
        name: (str) name of the plugin
        dllpath: (Path) path of the plugin binary (a .so, .dll or .dylib file)
        installed_in_system_folder: (bool) is this installed in the systems folder?
        installed_manifest_path: (Path) the path to the installation manifest (a .json file)
        versionstr: (str) the installed version, as str (if installed via risset)
    """
    name: str
    dllpath: Path
    versionstr: str = ''
    installed_manifest_path: Path | None = None
    installed_in_system_folder: bool = False

    @property
    def versiontuple(self) -> tuple[int, int, int]:
        return _version_tuple(self.versionstr) if self.versionstr and self.versionstr != UNKNOWN_VERSION else (0, 0, 0)


def user_plugins_path(version: int | tuple[int, int] | None = None) -> Path:
    """
    Return the install path for user plugins

    This returns the default path or the value of $CS_USER_PLUGINDIR. The env
    variable has priority

    Args:
        version: the csound version for which to determine the user plugins path

    Returns:
        the user plugins path, as a Path object. It does not need to exist
    """
    if version is None:
        major = _session.csound_version_tuple[0]
    elif isinstance(version, tuple):
        major = version[0]
    elif isinstance(version, int):
        major = version
    else:
        raise TypeError(f"Expected an int major version (7), a version "
                        f"tuple (7, 0) or None to use the installed version, "
                        f"got {version}")
    minor = 0
    if major != 7:
        raise ValueError(f"Unsupported csound major version: {major}. "
                         f"Csound 6 is no longer supported")
    cs_user_plugindir = os.getenv("CS_USER_PLUGINDIR")

    if cs_user_plugindir is not None:
        return Path(cs_user_plugindir)
    key = f'user_plugins_path_{major}.{minor}'
    cached = _session.cache.get(key)
    if isinstance(cached, Path):
        return cached
    if sys.platform == 'linux':
        if "FLATPAK_ID" in os.environ:
            xdgdata = os.getenv("XDG_DATA_HOME")
            if not xdgdata:
                raise OSError("FLATPAK_ID is set but XDG_DATA_HOME is not defined")
            pluginsdir = Path(xdgdata) / f"csound/{major}.{minor}/plugins64"
        else:
            pluginsdir = f'$HOME/.local/lib/csound/{major}.{minor}/plugins64'
    elif sys.platform == 'win32':
        localappdata = os.environ.get("LOCALAPPDATA")
        if localappdata:
            pluginsdir = str(Path(localappdata) / "csound" / f"{major}.{minor}" / "plugins64")
        else:
            pluginsdir = str(Path.home() / "AppData" / "Local" / "csound" / f"{major}.{minor}" / "plugins64")
    elif sys.platform == 'darwin':
        pluginsdir = f'$HOME/Library/csound/{major}.{minor}/plugins64'
    else:
        raise RuntimeError(f"Platform not supported: {sys.platform}")
    out = Path(os.path.expandvars(pluginsdir))
    _session.cache[key] = out
    return out


def _is_glob(s: str) -> bool:
    return glob.has_magic(s)


def _zip_member_is_safe(name: str) -> bool:
    """Reject absolute paths, drive letters and '..' escapes (ZipSlip)"""
    p = Path(name)
    if p.is_absolute() or p.drive:
        return False
    if ".." in p.parts:
        return False
    return True


def _zip_safe_extract(z, name: str, outfolder: Path) -> Path:
    if not _zip_member_is_safe(name):
        raise RuntimeError(f"Refusing to extract unsafe zip entry: {name!r}")
    # ZipInfo.is_dir() exists on 3.6+; fall back to trailing slash check
    target = (outfolder / name).resolve()
    if not target.is_relative_to(outfolder.resolve()):
        raise RuntimeError(f"Refusing to extract zip entry outside destination: {name!r}")
    return Path(z.extract(name, path=outfolder.as_posix()))


def _zip_extract_folder(zipfile: Path,
                        folder: str,
                        cleanup=True,
                        destroot: Path | None = None
                        ) -> Path:
    if not _zip_member_is_safe(folder):
        raise RuntimeError(f"Refusing to extract unsafe zip folder: {folder!r}")
    foldername = os.path.split(folder)[1]
    root = Path(tempfile.mkdtemp(prefix="risset-zip-", dir=_session.temp_root()))
    from zipfile import ZipFile
    with ZipFile(zipfile, 'r') as z:
        pattern = folder + '/*'
        extracted = [_zip_safe_extract(z, name, root) for name in z.namelist()
                     if fnmatch.fnmatch(name, pattern)]
    _debug(f"_zip_extract_folder: Extracted files from folder {folder}: {extracted}")
    if destroot is None:
        destroot = Path(tempfile.mkdtemp(prefix="risset-extract-", dir=_session.temp_root()))
    else:
        destroot.mkdir(parents=True, exist_ok=True)
    destfolder = destroot / foldername
    if destfolder.exists():
        _debug(f"_zip_extract_folder: Destination folder {destfolder} already exists, removing")
        _rm_dir(destfolder)
    shutil.move((root / folder).as_posix(), destfolder.as_posix())
    if not (destfolder.exists() and destfolder.is_dir()):
        raise RuntimeError(f"Failed to extract folder '{folder}' from '{zipfile}'")
    if cleanup:
        _rm_dir(root)
    return destfolder


def _zip_extract(zipfile: Path, patterns: list[str]) -> list[Path]:
    """
    Extract multiple files from zip

    Args:
        zipfile: the zip file to extract from
        patterns: a list of filenames or glob patterns

    Returns:
        a list of output files extracted. If glob patterns were used there might be
        more output files than number of patterns. Otherwise there is a 1 to 1
        relationship between input and output
    """
    outfolder = Path(tempfile.mkdtemp(prefix="risset-extract-", dir=_session.temp_root()))
    from zipfile import ZipFile
    with ZipFile(zipfile, 'r') as z:
        out: list[Path] = []
        zipped = z.namelist()
        _debug(f"Inspecting zipfile {zipfile}, contents: {zipped}")
        for pattern in patterns:
            if _is_glob(pattern):
                _debug(f"Matching names against pattern {pattern}")
                for name in zipped:
                    if name.endswith("/") and fnmatch.fnmatch(name[:-1], pattern):
                        # a folder
                        out.append(_zip_extract_folder(zipfile, name[:-1], destroot=outfolder))
                    elif fnmatch.fnmatch(name, pattern):
                        _debug(f"   Name {name} matches!")
                        out.append(_zip_safe_extract(z, name, outfolder))
                    else:
                        _debug(f"   Name {name} does not match")
            else:
                if pattern not in zipped:
                    raise KeyError(f"{pattern!r} not found in {zipfile}")
                out.append(_zip_safe_extract(z, pattern, outfolder))
    return out


def _zip_extract_file(zipfile: Path, extractpath: str) -> Path:
    """
    Extracts a file from a zipfile, returns the path to the extracted file

    Args:
        zipfile: the path to a local .zip file
        extractpath: the path to extract inside the .zip file

    Returns:
        the path of the extracted file.

    Raises KeyError if `extractpath` is not in `zipfile`
    """
    return _zip_extract(zipfile, [extractpath])[0]


def _plugin_extension() -> str:
    try:
        return {
            'linux': '.so',
            'darwin': '.dylib',
            'win32': '.dll'
        }[sys.platform]
    except KeyError:
        raise PlatformNotSupportedError(f"Platform not supported: {sys.platform}")


def _get_path_separator() -> str:
    """Returns the path separator for the current platform"""
    if sys.platform == "win32":
        return ";"
    return ":"


def _get_git_binary() -> str:
    if (path := _session.cache.get('git-binary')) is None:
        path = shutil.which("git")
        if not path or not os.path.exists(path):
            raise RuntimeError("git binary not found")
        _session.cache['git-binary'] = path
    return path


def _ensure_parent_exists(path: Path) -> None:
    if path.is_dir():
        parent = path
    else:
        parent = path.parent
    parent.mkdir(parents=True, exist_ok=True)


def _git_local_path(repo: str, update=False,
                    sparse_paths: list[str] | tuple[str, ...] | set[str] | None = None) -> Path:
    """
    Query the local path of the given repository, clone if needed

    Args:
        repo: the url of the git repository
        update: if not cloned, update the repo
        sparse_paths: paths/globs (relative to the repository root) which are
            needed from the repository. When cloning, only these paths are
            checked out (using a partial, sparse clone). Repositories which
            already exist as full clones are not converted here.
    """
    patterns = _normalize_sparse_patterns(sparse_paths) if sparse_paths else []
    if repo in _session.cloned_repos:
        destination = _session.cloned_repos[repo]
        if patterns:
            _git_sparse_add(destination, patterns)
        if update:
            _git_update(destination)
        return destination
    if not repo or not _is_git_url(repo):
        raise ValueError(f"Invalid repository name: {repo}")
    _debug(f"Querying local path for repo {repo}")
    reponame = _git_reponame(repo)
    destination = RISSET_CLONES_PATH / reponame
    if destination.exists():
        if not _is_git_repo(destination):
            raise RuntimeError(f"Expected {destination} to be a git repository")
        _session.cloned_repos[repo] = destination
        if patterns:
            _git_sparse_add(destination, patterns)
        if update:
            _git_update(destination)
    else:
        _git_clone_into(repo, destination=destination, depth=1, sparse_paths=patterns)
        _session.cloned_repos[repo] = destination
    return destination


def _git_clone_into(repo: str, destination: Path, depth=1,
                    sparse_paths: list[str] | tuple[str, ...] | set[str] | None = None) -> None:
    """
    Clone the given repository to the destination.

    Args:
        repo: the url to the repository
        destination: local path where the repository will be cloned
        depth: if > 0, the depth of the clone.
        sparse_paths: if given, perform a partial clone and only check out the
            given paths/globs (relative to the repository root).
    """
    if not isinstance(destination, Path):
        raise TypeError("destination should be a Path")
    if not destination.is_absolute():
        raise ValueError("Destination should be an absolute path")
    if destination.exists():
        raise OSError("Destination path already exists, can't clone git repository")
    gitbin = _get_git_binary()
    _ensure_parent_exists(destination)
    patterns = _normalize_sparse_patterns(sparse_paths) if sparse_paths else []
    args = [gitbin, "clone"]
    if patterns:
        # Avoid downloading blobs until they are actually needed by the
        # sparse checkout, and leave the working tree empty until the
        # sparse patterns are configured.
        args.extend(["--filter=blob:none", "--no-checkout"])
    if depth > 0:
        args.extend(["--depth", str(depth)])
    args.extend([repo, str(destination)])
    ret = _subproc_call(args)
    if ret != 0 and patterns:
        # Very old git versions or servers may not support partial clones.
        # Fall back to a normal shallow clone, keeping the sparse checkout.
        _debug(f"Partial clone of '{repo}' failed, retrying without --filter")
        _rm_dir(destination)
        fallback = [gitbin, "clone", "--no-checkout"]
        if depth > 0:
            fallback.extend(["--depth", str(depth)])
        fallback.extend([repo, str(destination)])
        ret = _subproc_call(fallback)
    if ret != 0:
        raise RuntimeError(f"git clone of '{repo}' failed with exit code {ret}")
    if patterns:
        try:
            _git_make_sparse(destination, patterns)
        except (RuntimeError, ValueError) as e:
            # Git is too old to support sparse checkouts (or the patterns are
            # invalid). Fall back to a normal full checkout rather than leaving
            # the repository empty.
            _errormsg(f"Could not set up a sparse checkout for '{repo}', "
                      f"using a full clone instead: {e}")
            _subproc_call([gitbin, "-C", destination.as_posix(), "sparse-checkout", "disable"])
        ret = _subproc_call([gitbin, "-C", destination.as_posix(), "checkout"])
        if ret != 0:
            raise RuntimeError(f"Could not check out sparse paths in '{destination}' "
                               f"(exit code {ret})")


def _git_repo_needs_update(repopath: Path) -> bool:
    """
    Check if a repository needs to be updated

    NB: for our use case, where no merges are expected, to update is just
    as fast as to check first and then act.
    """
    git = _get_git_binary()
    try:
        subprocess.run([git, "fetch"], cwd=str(repopath), check=True,
                       stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        headhash = subprocess.check_output([git, "rev-parse", "HEAD"],
                                           cwd=str(repopath)).decode('utf-8')
        upstreamhash = subprocess.check_output([git, "rev-parse", "@{u}"],
                                               cwd=str(repopath),
                                               stderr=subprocess.DEVNULL).decode('utf-8')
    except (subprocess.CalledProcessError, OSError):
        # No upstream configured or fetch failed: assume update needed
        # (caller will surface any pull error)
        return True
    _debug(f"Checking hashes, head: {headhash}, upstream: {upstreamhash}")
    return headhash != upstreamhash


def _git_update(repopath: Path, depth=0, check_if_needed=False) -> None:
    """
    Update the git repo at the given path
    """
    _debug(f"Updating git repository: {repopath}")
    if not repopath.exists():
        raise OSError(f"Can't find path to git repository {repopath}")
    if check_if_needed and not _git_repo_needs_update(repopath):
        _debug(f"Repository {repopath} up to date")
        return
    gitbin = _get_git_binary()
    args = [gitbin, "pull"]
    if depth > 0:
        args.extend(['--depth', str(depth)])
    if _session.debug:
        ret = subprocess.call(args, cwd=str(repopath))
    else:
        ret = subprocess.call(args, cwd=str(repopath), stdout=subprocess.PIPE)
    if ret != 0:
        raise RuntimeError(f"git pull in '{repopath}' failed with exit code {ret}")


def _git_update_many(repopaths: list[Path]) -> None:
    """
    Update several independent git repositories concurrently.

    Fetching is network-bound, so updating repositories sequentially makes
    `risset update` unnecessarily slow. Errors are re-raised in the original
    order after all updates have finished.
    """
    repos = list(dict.fromkeys(repopaths))
    if not repos:
        return
    if len(repos) == 1:
        _git_update(repos[0])
        return
    from concurrent.futures import ThreadPoolExecutor, as_completed
    max_workers = min(len(repos), 8)
    errors: dict[int, Exception] = {}
    with ThreadPoolExecutor(max_workers=max_workers) as executor:
        futures = {
            executor.submit(_git_update, repo): i
            for i, repo in enumerate(repos)
        }
        for future in as_completed(futures):
            index = futures[future]
            try:
                future.result()
            except Exception as e:
                errors[index] = e
    if errors:
        raise errors[min(errors)]


def _git_toplevel(path: str | Path) -> Path | None:
    """
    Return the root of the git working tree containing `path`, or None.

    `path` does not need to exist. In that case the closest existing parent is
    used, which lets us ask for the repository containing a file which has not
    been checked out yet.
    """
    p = Path(path)
    if not p.is_absolute():
        p = p.resolve()
    cachekey = p.as_posix()
    if cachekey in _session.git_toplevels:
        return _session.git_toplevels[cachekey]

    # Find the working tree by walking up the filesystem first. This avoids a
    # git subprocess for every path lookup, which dominates startup time.
    current = p
    while not current.exists() and current != current.parent:
        current = current.parent
    if not current.is_dir():
        current = current.parent
    top: Path | None = None
    probe = current
    while True:
        if (probe / ".git").exists():
            top = probe
            break
        if probe == probe.parent:
            break
        probe = probe.parent

    if top is None:
        # Fall back to git itself (e.g. for unusual git-dir setups).
        gitbin = shutil.which("git")
        if gitbin is None:
            _session.git_toplevels[cachekey] = None
            return None
        try:
            out = subprocess.check_output(
                [gitbin, "-C", current.as_posix(), "rev-parse", "--show-toplevel"],
                stderr=subprocess.DEVNULL).decode("utf-8").strip()
        except (subprocess.CalledProcessError, OSError):
            _session.git_toplevels[cachekey] = None
            return None
        top = Path(out)
    _session.git_toplevels[cachekey] = top
    return top


def _relative_to_clone(clonepath: Path, path: str | Path) -> str | None:
    """
    Return `path` as a posix path relative to `clonepath`, or None if outside.
    """
    try:
        rel = Path(path).resolve().relative_to(Path(clonepath).resolve())
    except (ValueError, OSError):
        return None
    relstr = rel.as_posix()
    return '' if relstr == '.' else relstr


def _sparse_pattern(relpath: str) -> str:
    """
    Convert a repository-relative path/glob to a non-cone sparse-checkout
    pattern. Directories can be marked by a trailing slash.
    """
    relpath = relpath.replace("\\", "/").lstrip("/")
    if not relpath or PurePosixPath(relpath).is_absolute():
        raise ValueError(f"Invalid sparse checkout path: {relpath!r}")
    isdir = relpath.endswith("/")
    parts = [part for part in relpath.split("/") if part not in ('', '.')]
    if not parts or any(part == '..' for part in parts):
        raise ValueError(f"Invalid sparse checkout path: {relpath!r}")
    pattern = "/" + "/".join(parts)
    if isdir:
        pattern += "/"
    return pattern


def _normalize_sparse_patterns(patterns: list[str] | tuple[str, ...] | set[str]) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for pattern in patterns:
        if not pattern:
            continue
        normalized = _sparse_pattern(pattern)
        if normalized not in seen:
            seen.add(normalized)
            out.append(normalized)
    return out


def _manifest_sparse_pattern(path: str) -> str:
    """The sparse pattern needed to check out the manifest pointed by `path`."""
    path = (path or '').replace("\\", "/").strip("/")
    if not path:
        return "risset.json"
    if path.endswith('.json'):
        return path
    return posixpath.join(path, "risset.json")


def _asset_sparse_patterns(patterns: list[str], base: str = '') -> list[str]:
    """
    Build sparse patterns for asset patterns relative to a repository folder.

    A pattern which does not contain glob characters can refer to either a
    file or a directory. In that case both forms are requested, since a
    trailing slash makes the pattern match a directory recursively.
    """
    out: list[str] = []
    base = base.strip('/')
    for pattern in patterns:
        if not pattern:
            continue
        pattern = pattern.replace("\\", "/")
        p = PurePosixPath(pattern)
        if p.is_absolute() or '..' in p.parts:
            continue
        full = posixpath.join(base, pattern) if base else pattern
        out.append(full)
        if not _is_glob(full) and not full.endswith('/'):
            out.append(full + '/')
    if not patterns and base:
        out.append(base)
    return out


def _plugin_sparse_patterns(plugin: Plugin) -> list[str]:
    """
    The paths which risset needs from the repository defining `plugin`.

    This includes the manifest folder's documentation, the complete examples
    folder (including any media files needed to run the examples) and any
    assets which are stored inside the same repository.
    """
    patterns: list[str] = []
    manifestfolder = plugin.cloned_path / plugin.manifest_relative_path
    basedir = _relative_to_clone(plugin.cloned_path, manifestfolder)
    if basedir is None:
        return patterns

    docfolder = plugin.doc_folder or "doc"
    docdir = _relative_to_clone(plugin.cloned_path, manifestfolder / docfolder)
    if docdir is not None:
        patterns.append(docdir + '/')

    examplesdir = posixpath.join(basedir, "examples") if basedir else "examples"
    patterns.append(examplesdir + '/')

    for asset in plugin.assets or []:
        if _is_url(asset.source):
            continue
        assetsource = Path(asset.source)
        assetdir = _relative_to_clone(plugin.cloned_path, assetsource)
        if assetdir is None:
            continue
        if asset.patterns:
            patterns.extend(_asset_sparse_patterns(asset.patterns, assetdir))
        elif assetdir:
            patterns.append(assetdir)
    return patterns


def _git_sparse_file(repopath: Path) -> Path | None:
    """
    Return the path to the sparse-checkout pattern file for a repository.
    """
    gitpath = repopath / ".git"
    if gitpath.is_dir():
        return gitpath / "info" / "sparse-checkout"
    gitbin = shutil.which("git")
    if gitbin is None:
        return None
    try:
        out = subprocess.check_output(
            [gitbin, "-C", repopath.as_posix(), "rev-parse", "--git-path",
             "info/sparse-checkout"],
            stderr=subprocess.DEVNULL).decode("utf-8").strip()
    except (subprocess.CalledProcessError, OSError):
        return None
    path = Path(out)
    return path if path.is_absolute() else repopath / path


def _git_is_sparse(repopath: Path) -> bool:
    gitbin = shutil.which("git")
    if gitbin is None:
        return False
    try:
        out = subprocess.check_output(
            [gitbin, "-C", repopath.as_posix(), "config", "--bool", "core.sparseCheckout"],
            stderr=subprocess.DEVNULL).decode("utf-8").strip()
    except (subprocess.CalledProcessError, OSError):
        return False
    return out == "true"


def _git_sparse_state(repopath: Path) -> tuple[Path | None, set[str] | None]:
    """
    Return (repository root, sparse patterns).

    The patterns are None if the repository is a full clone. The result is
    cached per session, since asking git for this on every lookup is slow.
    """
    top = _git_toplevel(repopath)
    if top is None:
        return None, None
    cachekey = top.as_posix()
    if cachekey in _session.sparse_checkouts:
        return top, _session.sparse_checkouts[cachekey]

    sparsefile = _git_sparse_file(top)
    # `git sparse-checkout disable` leaves the pattern file behind, so the
    # file alone is not enough to decide whether the checkout is sparse.
    if sparsefile is None or not sparsefile.is_file() or not _git_is_sparse(top):
        _session.sparse_checkouts[cachekey] = None
        return top, None
    patterns: set[str] = set()
    try:
        for line in sparsefile.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line and not line.startswith('#'):
                patterns.add(line)
    except OSError:
        return top, None
    _session.sparse_checkouts[cachekey] = patterns
    return top, patterns


def _git_sparse_add(repopath: Path, patterns: list[str] | tuple[str, ...] | set[str]) -> None:
    """
    Add patterns to an already sparse checkout.

    Full clones are left untouched: converting them is done explicitly with
    `_git_make_sparse` once all needed paths are known. Patterns which are
    already present are skipped, so repeated calls are essentially free.
    """
    patterns = _normalize_sparse_patterns(patterns)
    if not patterns:
        return
    top, existing = _git_sparse_state(repopath)
    if top is None or existing is None:
        return
    missing = [pattern for pattern in patterns if pattern not in existing]
    if not missing:
        return
    gitbin = _get_git_binary()
    _debug(f"Adding sparse checkout paths to {top}: {', '.join(missing)}")
    ret = _subproc_call([gitbin, "-C", top.as_posix(), "sparse-checkout", "add", *missing])
    if ret != 0:
        # Older git versions do not have `sparse-checkout add`; merge the
        # existing patterns with the new ones and use `set` instead.
        allpatterns = _normalize_sparse_patterns([*existing, *missing])
        ret = _subproc_call([gitbin, "-C", top.as_posix(), "sparse-checkout",
                             "set", *allpatterns])
    if ret != 0:
        raise RuntimeError(f"Could not update sparse checkout in '{top}' (exit code {ret})")
    existing.update(missing)


def _git_make_sparse(repopath: Path, patterns: list[str] | tuple[str, ...] | set[str]) -> None:
    """
    Ensure `repopath` is a sparse checkout containing at least `patterns`.

    Existing full clones are converted, which also removes files that are not
    needed by risset. Then the function is a no-op for future runs.
    """
    patterns = _normalize_sparse_patterns(patterns)
    if not patterns:
        return
    top, existing = _git_sparse_state(repopath)
    if top is None:
        return
    if existing is not None:
        _git_sparse_add(top, patterns)
        return
    gitbin = _get_git_binary()
    _debug(f"Converting {top} to a sparse checkout: {', '.join(patterns)}")
    ret = _subproc_call([gitbin, "-C", top.as_posix(), "sparse-checkout", "init", "--no-cone"])
    if ret != 0:
        raise RuntimeError(f"Could not initialize sparse checkout in '{top}' (exit code {ret})")
    ret = _subproc_call([gitbin, "-C", top.as_posix(), "sparse-checkout", "set", *patterns])
    if ret != 0:
        # Do not leave a full clone half-converted to an empty checkout.
        _subproc_call([gitbin, "-C", top.as_posix(), "sparse-checkout", "disable"])
        raise RuntimeError(f"Could not configure sparse checkout in '{top}' (exit code {ret})")
    _session.sparse_checkouts[top.as_posix()] = set(patterns)


def _version_tuple(versionstr: str) -> tuple[int, int, int]:
    """ Convert a version string to its integer parts """
    if not versionstr:
        raise ValueError("versionstr is empty")
    parts = versionstr.split(".", maxsplit=3)
    try:
        ints = [int(part) for part in parts]
    except ValueError:
        raise ValueError(f"Could not parse version '{versionstr}'")

    if len(ints) == 1:
        ints += [0, 0]
    elif len(ints) == 2:
        ints.append(0)
    elif len(ints) > 3:
        _debug("Too many version parts (max. 3), using the first 3")
        ints = ints[:3]
    i1, i2, i3 = ints
    return i1, i2, i3


def _find_system_plugins_path(possible_paths: list[Path]) -> Path | None:
    """
    Given a list of possible paths, find the folder where the system plugins are installed
    """
    ext = _plugin_extension()
    _debug("> Searching system plugins dir: ")
    if sys.platform == 'win32':
        dll = "arrays.dll"
    elif sys.platform == 'darwin':
        dll = "librtauhal.dylib"
    else:
        dll = "libarrays" + ext

    for d in possible_paths:
        path = d.expanduser().resolve()
        if not path.is_dir() or not path.exists():
            _debug(">> searched", d, "path does not exist...")
            continue
        plugins = list(path.glob("*" + ext))
        if not plugins:
            _debug(f">> path {d} exists, but has no plugins, skipping")
        elif any(plugin for plugin in plugins if dll == plugin.name):
            _debug(">> Found opcodes dir:", d)
            return path
        else:
            _debug(f">> Path {d} exists, but has no system plugins\n"
                   f"   Plugins found here: {', '.join(plugin.name for plugin in plugins)}")
    return None


def _load_installation_manifest(path: Path) -> dict:
    """
    Load an installation manifest

    An installation manifest is a json file produced during installation,
    with metadata about what was installed (plugin, name, assets, etc).

    Raises json.JSONDecodeError if the manifest's json could not be parsed
    """
    if path.suffix != '.json':
        raise ValueError(f"Installation manifest should be a .json file: {path}")
    try:
        with open(path, encoding="utf-8") as f:
            d = json.load(f)
        return d
    except json.JSONDecodeError as e:
        _errormsg(f"Could not parse manifest json: {path}")
        raise e


def _is_url(s: str) -> bool:
    """
    Is `s` a valid url?

    Args:
        s: URL address string to validate
    """
    result = urllib.parse.urlparse(str(s))
    return bool(result.scheme and result.netloc)


def _parse_pluginkey(pluginkey: str) -> tuple[str, str]:
    """
    Given a key pluginname@version, return (pluginname, version)

    Handle cases where the pluginkey has no version
    """
    if "@" in pluginkey:
        name, version = pluginkey.rsplit("@", maxsplit=1)
    else:
        name = pluginkey
        version = "0.0.0"
    return name, version


def _normalize_version(version: str, default="0.0.0") -> str:
    try:
        versiontup = _version_tuple(version)
    except ValueError as e:
        _errormsg(f"Error while parsing version {version}: %s (Exception: {e})")
        return default
    return ".".join(str(i) for i in versiontup)


def _expand_substitutions(s: str, substitutions: dict[str, str]) -> str:
    """
    Expands variables of the form $var or ${var}
    """
    from string import Template
    t = Template(s)
    return t.substitute(substitutions)


def _parse_binarydef(binarydef: dict, substitutions: dict[str, str]) -> Binary:
    """
    Parses a binary definition within a risset.json dict

    A binary definition has the form

    {   "platform": str,
        "url": str,
        "build_platform": str,
        "extractpath": str (optional)
    }

    * platform: one of 'linux', 'windows', 'macos', optionally followed by the architecture,
        separated by a '-' sign. Possible architectures: 'x86_64', 'arm64'. In all linux, windows and macos
        the default architecture is 'x86_64'.
    * url: the url where to download the binary. It can be an url to the binary itself, to a .zip file,
        or to a git repository
    * build_platform: optional information about the platform where the given binary was built. This serves as
        reference for a user. For example, in linux a build platform might be "Ubuntu 20.04". This normally marks
        the lower bound for compatibility.
    * extractpath: if the case where the url does not point to a binary, extractpath should be used
        to indicate the location of the binary within the .zip file or within the git repository
    """
    if not isinstance(binarydef, dict):
        raise SchemaError(f"Binary definition should be a dict, got {binarydef!r}")
    platform = _enforce_key(binarydef, 'platform', str)
    normalized_platform = _normalize_platform(platform)
    if not normalized_platform:
        raise ParseError(f"Platform '{platform}' not supported. "
                         f"Possible platforms are {_supported_platforms}. ")

    url = _enforce_key(binarydef, 'url', str, )
    csound_version = _enforce_key(binarydef, 'csound_version', str)

    if not _parse_version(csound_version).supports_csound7():
        raise Csound6BinaryError(
            f"binary is for csound 6 ({csound_version}); csound 6 is no longer supported")

    url = _expand_substitutions(url, substitutions)
    build_platform = binarydef.get('build_platform', 'unknown')
    return Binary(platform=normalized_platform, url=url, build_platform=build_platform,
                  extractpath=binarydef.get('extractpath', ''),
                  post_install_script=binarydef.get('post_install', ''),
                  csound_version=csound_version)


def _parse_asset(assetdef: dict, defaultsource: str) -> Asset:
    source = assetdef.get('url', defaultsource)
    extractpath = assetdef.get('extractpath') or assetdef.get('path')
    if not source and not extractpath:
        raise ParseError("Asset definition should have an URL or an extractpath key")
    paths = extractpath.split(";") if extractpath else []
    paths = [p for p in paths if p]
    return Asset(source=source, patterns=paths, platform=assetdef.get('platform', 'all'), name=assetdef.get('name', ''))


def _enforce_key[T](d: dict, key: str, expected_type: type[T]) -> T:
    if key not in d:
        raise SchemaError(f"dict has no {key} key")
    value = d[key]
    if value is None:
        raise SchemaError(f"dict has no {key} key")
    if not isinstance(value, expected_type):
        raise SchemaError(f"value for key '{key}' should be of type {expected_type.__name__}, got {type(value).__name__}")
    return value


def _plugin_from_dict(d: dict, pluginurl: str, subpath: str) -> Plugin | None:
    """
    Args:
        d: the loaded json
        pluginurl: the url of this plugin
        subpath: the path of the manifest's folder, relative to the root of the repository

    Returns:
        a Plugin, or None if the plugin defines no binary for csound >= 7
    """
    clonepath = _git_local_path(pluginurl)
    version = _normalize_version(_enforce_key(d, 'version', str))
    pluginname = _enforce_key(d, 'name', str)
    opcodes = _enforce_key(d, 'opcodes', list)
    opcodes.sort()
    substitutions = {key: str(value) for key, value in d.items() if isinstance(value, (int, float, str))}

    binaries: list[Binary] = []
    binarydefs = _enforce_key(d, 'binaries', list)
    skipped_csound6 = 0
    for binarydef in binarydefs:
        if not isinstance(binarydef, dict):

            _errormsg(f"{pluginname}: Parsing 'binaries' key, expected a dict, got")
            raise SchemaError(f"Parsing 'binaries', Expected a dict, got {binarydef}")
        try:
            # _debug(f"Parsing binary definition for {pluginname}: {binarydef}")
            binary = _parse_binarydef(binarydef, substitutions=substitutions)
            binaries.append(binary)
        except Csound6BinaryError as e:
            skipped_csound6 += 1
            _debug(f"Skipping csound 6 binary for plugin {d.get('name', '??')}: {e}")
        except ParseError as e:
            _errormsg(f"Failed to parse binary definition for plugin {d.get('name', '??')}")
            _errormsg(f"... source data: {binarydef}")
            _errormsg(str(e))

    if not binaries:
        if skipped_csound6:
            _debug(f"Plugin {pluginname} defines no binary for csound >= 7 "
                   f"({skipped_csound6} csound 6 binary/binaries skipped); skipping it")
            return None
        raise SchemaError("No valid binaries defined")

    manifest_local_folder = clonepath / subpath
    if not manifest_local_folder.exists():
        _errormsg(f"The local manifest folder corresponding to plugin {pluginname} was not found "
                  f"({manifest_local_folder})")

    assets: list[Asset] = []
    if assetdefs := d.get('assets'):
        if not isinstance(assetdefs, list):
            raise SchemaError(f"assets should hold a list of asset definitions, got {assetdefs}")
        posix_folder = manifest_local_folder.as_posix()
        for assetdef in assetdefs:
            try:
                assets.append(_parse_asset(assetdef, defaultsource=posix_folder))
            except ParseError as e:
                _errormsg(str(e))

    return Plugin(
        name=_enforce_key(d, 'name', str),
        version=version,
        short_description=_enforce_key(d, 'short_description', str),
        author=_enforce_key(d, 'author', str),
        email=_enforce_key(d, 'email', str),
        opcodes=opcodes,
        binaries=binaries,
        doc_folder=d.get('doc', ''),
        long_description=d.get('long_description', ''),
        url=pluginurl,
        manifest_relative_path=subpath,
        assets=assets,
        cloned_path=_git_local_path(pluginurl)
    )


def _resolve_path(path: str | Path,
                  basedir: str | Path | None = None
                  ) -> Path:
    """
    Convert path to absolute, use `basedir` or the cwd as base
    """
    p = Path(path)
    if p.is_absolute():
        return p.resolve()
    if basedir is None:
        return (Path.cwd()/p).resolve()
    return (Path(basedir) / p).resolve()


def _rm_dir(path: Path) -> None:

    if not path.exists():
        return

    # On windows rmtree might fail when a file is marked as read-only
    # This is the case inside a git repo.
    # Solution taken from: https://bugs.python.org/issue43657
    def remove_readonly(func, path, exc_info):
        """Clear the readonly bit and reattempt the removal"""
        # ERROR_ACCESS_DENIED = 5
        exc = exc_info[1]
        winerror = getattr(exc, 'winerror', None)
        if func not in (os.unlink, os.rmdir) or winerror != 5:
            raise exc
        os.chmod(path, stat.S_IWRITE)
        func(path)

    shutil.rmtree(path.as_posix(), onerror=remove_readonly)


def _copy_recursive(src: Path, dest: Path) -> None:
    if not dest.exists():
        raise OSError(f"Destination path ({dest.as_posix()}) does not exist")
    if not dest.is_dir():
        raise OSError(f"Destination path ({dest.as_posix()}) should be a directory")

    if src.is_dir():
        _debug(f"Copying all files under {str(src)} to {str(dest)}")
        for f in src.glob("*"):
            _debug("    ", str(f))
            if f.is_dir():
                shutil.copytree(f.absolute().as_posix(), dest.as_posix())
            else:
                shutil.copy(f.as_posix(), dest.as_posix())
    else:
        _debug(f"Copying file {str(src)} to {str(dest)}")
        shutil.copy(src.as_posix(), dest.as_posix())


def _read_plugindef(filepath: str | Path,
                    url: str = '',
                    manifest_relative_path: str = ''
                    ) -> Plugin | None:
    """
    Create a Plugin from a plugin definition file (risset.json)

    Args:
        filepath: an absolute path to the plugin definition
        manifest_relative_path: relative path to manifest

    Returns:
        a Plugin, or None if the plugin defines no binary for csound >= 7

    Raises SchemaError if the definition is invalid (it does not define
    all needed keys) or json.JSONDecodeError if the json itself is not correctly formatted
    """
    # absolute path
    path = Path(filepath).resolve()

    if not path.exists():
        raise SchemaError(f"plugin definition file ({path}) not found")

    if path.suffix != ".json":
        raise SchemaError("Plugin definition file should be a .json file")

    try:
        with open(path, encoding="utf-8") as f:
            d = json.load(f)
    except json.decoder.JSONDecodeError as e:
        _errormsg(f"Could not parse json file {path}:\n    {e}")
        raise e

    _debug(f"... {path}: manifest json ok")

    try:
        plugin = _plugin_from_dict(d, pluginurl=url, subpath=manifest_relative_path)
    except SchemaError as e:
        _errormsg(f"Error while processing {filepath}")
        raise e
    except Exception as e:
        _errormsg(f"Unknown error while processing {filepath}")
        raise e

    return plugin


def _make_install_manifest(plugin: Plugin, assetfiles: list[str] | None = None
                           ) -> dict:
    """
    Create an installation manifest dict

    Args:
        plugin: the Plugin corresponding to this installation manifest
        assetfiles: if given, a list of asset filenames installed by this plugin
            (only the filenames, no path: all assets are placed in a flat folder
            under the plugins prefix)
    """
    platform_id = _session.platformid
    binary = plugin.find_binary(platformid=platform_id)
    if not binary:
        raise RuntimeError(f"No binary found for plugin {plugin.name} (platform: {platform_id}")

    out: dict[str, Any] = {}
    out['name'] = plugin.name
    out['author'] = plugin.author
    out['email'] = plugin.email
    out['version'] = plugin.version
    out['opcodes'] = plugin.opcodes
    out['long_description'] = plugin.long_description
    out['short_description'] = plugin.short_description
    out['build_platform'] = binary.build_platform
    out['binary'] = binary.binary_filename()
    out['platform'] = platform_id
    out['assetfiles'] = assetfiles or []
    return out


def _print_with_line_numbers(s: str) -> None:
    for i, line in enumerate(s.splitlines()):
        print(f"{i+1:003d} {line}")


def _filename_from_content_disposition(cd: str) -> str:
    """
    Get filename from content-disposition

    Via: https://www.codementor.io/@aviaryan/downloading-files-from-urls-in-python-77q3bs0un

    Args:
        cd: content disposition

    Returns:
        the filename or an empty string
    """
    if not cd:
        return ''
    fname = re.findall('filename=(.+)', cd)
    if len(fname) == 0:
        return ''
    return fname[0]


def _sanitize_download_filename(name: str) -> str:
    """Strip paths/queries and allowlist chars; fall back to a generic name"""
    name = urllib.parse.unquote(name).split("?")[0].split("#")[0]
    name = os.path.basename(name.strip().strip('"').strip("'"))
    name = re.sub(r'[^A-Za-z0-9._-]', '_', name).strip("._") or "download"
    return name[:128]


def _download_file(url: str, destination_folder='', cache=True) -> Path:
    """
    Download the given url. Raises RuntimeError if failed

    Args:
        url: the url to download from
        destination_folder: if given, the folder to place the downloaded file. Defaults to
            the temporary folder.
        cache: if False, bypass the cache.
    """
    baseoutfile = _sanitize_download_filename(os.path.split(url)[1] or "download")
    cachedpath = _session.downloaded_files.get(url)
    if cachedpath is not None and cache:
        _debug("Found file in the cache, no need to download")
        if destination_folder:
            destpath = Path(destination_folder) / baseoutfile
            _debug(f"Copying cached downloaded file '{cachedpath}' to '{destpath}'")
            shutil.copy(cachedpath, destpath)
            return destpath
        else:
            return cachedpath
    _debug("Downloading url", url)
    import requests
    try:
        resp = requests.get(url, verify=True, allow_redirects=True, timeout=30)
        resp.raise_for_status()
        contentdisp = resp.headers.get('content-disposition')
        if contentdisp is not None:
            contentdisp_filename = _filename_from_content_disposition(contentdisp)
            if contentdisp_filename:
                baseoutfile = _sanitize_download_filename(contentdisp_filename)

    except requests.ConnectionError as err:
        _errormsg(f"Connection error while trying to download url: '{url}'")
        raise err
    except requests.HTTPError as err:
        _errormsg(f"HTTP error while trying to download url: '{url}': {err}")
        raise err
    except Exception as err:
        _errormsg(f"Unknown exception while trying to download url: '{url}'")
        raise err

    if not destination_folder:
        destination_folder = tempfile.gettempdir()
    Path(destination_folder).mkdir(parents=True, exist_ok=True)
    destpath = Path(destination_folder) / baseoutfile
    _debug(f"Writing downloaded content from url '{url}' to file '{destpath}'")
    # Atomic write via temp file in the same folder (no hash verification yet, see TODO.md)
    fd, tmppath = tempfile.mkstemp(dir=destination_folder, prefix="risset-dl-")
    try:
        with os.fdopen(fd, 'wb') as f:
            f.write(resp.content)
        os.replace(tmppath, destpath)
    except BaseException:
        try:
            os.unlink(tmppath)
        except OSError:
            pass
        raise
    _session.downloaded_files[url] = destpath
    return destpath


def _check_mimetype(path: Path) -> str:
    """
    Checks the mimetype of the given path, returns an error message
    """
    import filetype
    out = filetype.guess(path.as_posix())
    if out is None:
        return "Unknown mimetype"
    ext = path.suffix
    mimes = {
        '.zip': 'application/zip',
        '.so': 'application/x-executable',
        '.dylib': 'application/x-executable',
        '.dll': 'application/x-executable',
    }
    if ext not in mimes:
        return f"Unknown suffix: {ext}"
    if out.mime != mimes[ext]:
        return f"Expected {mimes[ext]}, got {out.mime}"
    return ''


def default_system_plugins_path(major: int | None = None, minor=0) -> list[Path]:
    if major is None:
        major = _session.csound_version_tuple[0]
    platform = _session.platform

    if platform == 'linux':
        possible_dirs = [f"/usr/local/lib/csound/plugins64-{major}.{minor}",
                         f"/usr/lib/csound/plugins64-{major}.{minor}",
                         f"/usr/lib/x86_64-linux-gnu/csound/plugins64-{major}.{minor}",
        ]
        if 'FLATPAK_ID' in os.environ:
            possible_dirs.append(f"/app/lib/csound/plugins64-{major}.{minor}")

        if _session.architecture == 'arm64':
            # This is where debian in raspberry pi installs csound's plugins
            possible_dirs.append(f"/usr/lib/arm-linux-gnueabihf/csound/plugins64-{major}.{minor}/")
    elif platform == 'macos':
        # The path based on ~ is used when csound is compiled from source.
        # We give that priority since if a user is doing that, it is probably someone who knows
        # what she is doing
        MAC_CSOUNDLIB = 'CsoundLib64'
        API_VERSION = f'{major}.{minor}'
        HOME = os.getenv("HOME")
        possible_dirs = [
            f"/usr/local/opt/csound/Frameworks/{MAC_CSOUNDLIB}.framework/Versions/{API_VERSION}/Resources/Opcodes64",
            f"{HOME}/Library/Frameworks/{MAC_CSOUNDLIB}.framework/Versions/{API_VERSION}/Resources/Opcodes64",
            f"/Library/Frameworks/{MAC_CSOUNDLIB}.framework/Versions/{API_VERSION}/Resources/Opcodes64",
            f"/usr/local/lib/csound/plugins64-{API_VERSION}",
            f"/usr/lib/csound/plugins64-{API_VERSION}"
        ]
    elif platform == "windows":
        possible_dirs = [f"C:\\Program Files\\Csound{major}_x64\\plugins64"]
        path = os.getenv('PATH')
        if path is None:
            raise RuntimeError("Could not determine the value of the PATH env variable")
        pathfolders = path.split(os.pathsep)
        possible_dirs += pathfolders
    else:
        raise PlatformNotSupportedError(f"Platform {platform} not supported")
    return [Path(p).absolute() for p in possible_dirs]


def system_plugins_path(majorversion: int | None = None) -> Path | None:
    """
    Get the path were system plugins are installed.

    The env variable OPCODEXDIR64 has priority
    """
    if majorversion is None:
        majorversion = _session.csound_version_tuple[0]
    elif majorversion != _session.csound_version_tuple[0]:
        _debug(f"Queried system plugin path for csound version {majorversion}, but "
               f"csound's version is {_session.csound_version}")
    if majorversion == 0:  # csound not found
        return None
    if (out := _session.cache.get(f'system_plugins_path_{majorversion}', _UNSET)) is _UNSET:
        if majorversion != 7:
            raise ValueError(f"Expected major version 7, got {majorversion}")
        _session.cache[f'system_plugins_path_{majorversion}'] = out = _system_plugins_path(majorversion=majorversion)
    return out


def _envvar_opcodedir() -> tuple[str | None, str]:
    """
    Returns the value of the environment variable for the opcodedir

    The varname is OPCODE7DIR64 for csound 7.
    32 bit versions are not supported at the moment

    Returns:
        a tuple (value: str | None, varname: str). We differentiate the empty
        string from None, which means that the variable is unset
    """
    varname = "OPCODE7DIR64"
    value = os.getenv(varname)
    return value, varname


def _system_plugins_path(majorversion: int = 7) -> Path | None:
    if majorversion == 0:
        return None
    opcodedir, varname = _envvar_opcodedir()
    if opcodedir:
        _debug(f"Env variable {varname}, set to {opcodedir}")
        possible_paths = [Path(p) for p in opcodedir.split(_get_path_separator())]
    else:
        possible_paths = default_system_plugins_path(major=majorversion)

    out = _find_system_plugins_path(possible_paths)
    if not out:
        _debug(f"System plugins path not found. Searched paths: {[_.as_posix() for _ in possible_paths]}")
        _debug(f"Csound version: {_session.csound_version}, version tuple: {_session.csound_version_tuple}")
        return None
    assert out.exists() and out.is_dir() and out.is_absolute()
    return out


def user_installed_dlls(majorversion: int | None = None, pluginspath: str | Path = '') -> list[Path]:
    """
    Return a list of plugins installed at the user plugin path.
    """
    if majorversion is None:
        majorversion = _session.csound_version_tuple[0]
    elif majorversion != _session.csound_version_tuple[0]:
        _debug(f"Querying installed dlls for csound version {majorversion}, "
               f"csound's version is {_session.csound_version_tuple}")
    path = Path(pluginspath) if pluginspath else user_plugins_path(version=majorversion)
    out = list(path.glob("*" + _plugin_extension())) if path and path.exists() else []
    return out


def system_installed_dlls(majorversion: int | None = None) -> list[Path]:
    """
    List of plugins installed at the system's path
    """
    if majorversion is None:
        majorversion = _session.csound_version_tuple[0]
    if (out := _session.cache.get(f'system_installed_dlls_{majorversion}')) is None:
        path = system_plugins_path(majorversion=majorversion)
        if path is not None and path.exists():
            ext = _plugin_extension()
            out = list(path.glob("*" + ext))
        else:
            out = []
            _debug(f"WARNING! No system plugins found! path: {path}, csound version: {majorversion}")
        _session.cache[f'system_installed_dlls_{majorversion}'] = out
    return out


class MainIndex:
    """
    This class holds risset's main index
    """
    def __init__(self,
                 data_repo: Path | None = None,
                 update=False,
                 major_version: int | None = None,
                 plugins_path: Path | str = ''):
        """
        Args:
            data_repo: the local path to clone the git main index repository to
            update: if True, update index prior to parsing
            plugins_path: path to the user plugins path, if this is not the default.
        """
        csound_installed: bool = _session.csound_found()
        t = time.perf_counter()
        if major_version is None:
            major, minor = _session.csound_version_tuple
            major_version = major

        if data_repo is None:
            data_repo = RISSET_ROOT / 'risset-data'
        assert isinstance(data_repo, Path)
        assert isinstance(major_version, int)
        self.indexfile = data_repo / "rissetindex.json"
        if not data_repo.exists():
            updateindex = False
            _git_clone_into(INDEX_GIT_REPOSITORY, data_repo, depth=1,
                            sparse_paths=[_manifest_sparse_pattern('rissetindex.json')])
        else:
            updateindex = update
        assert data_repo.exists()
        assert _is_git_repo(data_repo)
        assert self.indexfile.exists(), f"Main index file not found, searched: {self.indexfile}"

        self.csound_installed = csound_installed
        self.datarepo: Path = data_repo
        self.majorversion: int = major_version
        self.pluginsources: dict[str, IndexItem] = {}
        self.plugins: dict[str, Plugin] = {}
        self._cache: dict[str, Any] = {}
        self.user_plugins_path = Path(plugins_path) if plugins_path else user_plugins_path(version=self.majorversion)
        self.system_plugins_path = system_plugins_path(majorversion=self.majorversion)
        self._parse_index(updateindex=updateindex, updateplugins=update, stop_on_errors=False)
        assert not self._cache
        _debug(f"User plugins path: {self.user_plugins_path}")
        if update:
            # the plugin sources were git-updated, so discard any
            # cached manpage parses from disk
            self.clear_manpage_cache()
        _debug(f"Main index parsed in {time.perf_counter() - t:.2f}s")

    def is_custom(self) -> bool:
        """
        Returns True if the user has a custom plugins path or has set the OPCODE7DIR64 env variable
        """
        return (self.user_plugins_path != user_plugins_path(version=self.majorversion) or
                _envvar_opcodedir()[0] is not None)

    def _parse_index(self, updateindex=False, updateplugins=False, stop_on_errors=True) -> None:
        """
        Parse the main index and each entity defined within it

        If there are errors for a plugin definition, this plugin is skipped and an
        error message is printed, unless fail_if_error is True, in which case the
        whole operation is cancelled
        """
        self.plugins.clear()
        self.pluginsources.clear()
        self._cache.clear()
        checked_urls: set[str] = set()
        if updateindex:
            from concurrent.futures import ThreadPoolExecutor
            # Read the current index before touching it. Its plugin list lets
            # us check plugin remotes while the index repository itself is
            # being updated.
            oldindexstr = None
            try:
                oldindexstr = self.indexfile.read_text(encoding="utf-8")
            except OSError:
                pass
            oldplugins: dict = {}
            if oldindexstr:
                try:
                    oldplugins = json.loads(oldindexstr).get('plugins', {})
                except json.JSONDecodeError:
                    oldplugins = {}
            with ThreadPoolExecutor(max_workers=1) as executor:
                data_update = executor.submit(_git_update, self.datarepo)
                if updateplugins:
                    oldrepos: list[Path] = []
                    for plugindef in oldplugins.values():
                        if not isinstance(plugindef, dict):
                            continue
                        url = plugindef.get('url')
                        if not url or not isinstance(url, str) or not _is_git_url(url):
                            continue
                        checked_urls.add(url)
                        destination = RISSET_CLONES_PATH / _git_reponame(url)
                        if destination.exists() and _is_git_repo(destination):
                            oldrepos.append(destination)
                    _git_update_many(oldrepos)
                data_update.result()

        with open(self.indexfile, encoding="utf-8") as f:
            indexstr = f.read()
        try:
            d = json.loads(indexstr)
        except json.JSONDecodeError as err:
            _errormsg(f"Error while parsing json index file {self.indexfile}")
            _print_with_line_numbers(indexstr)
            raise RuntimeError(f"Could not parse index file: {err}")

        self.version = d.get('version', '')
        plugins: dict[str, Plugin] = d.get('plugins', {})
        manifest_patterns: dict[str, set[str]] = {}

        for name, plugindef in plugins.items():
            assert isinstance(name, str)
            assert isinstance(plugindef, dict)
            url = plugindef.get('url')
            if not url:
                _errormsg(f"Invalid plugin source definition for plugin {name}: {plugindef}")
                raise ValueError(f"Error while parsing the risset index. "
                                 f"Plugin {name} does not define a url")
            assert isinstance(url, str)
            assert _is_git_url(url), f"url for plugin {name} is not a git repository: {url}"
            path = plugindef.get('path', '')
            pluginsource = IndexItem(name=name, url=url, path=path)
            self.pluginsources[name] = pluginsource
            manifest_patterns.setdefault(url, set()).add(_manifest_sparse_pattern(path))

        # Check out the manifests first, so that they can be read without
        # downloading the rest of the repository. Repositories which were not
        # already checked above are updated here, still in parallel.
        repos_to_update: list[Path] = []
        for url, patterns in manifest_patterns.items():
            destination = RISSET_CLONES_PATH / _git_reponame(url)
            existed = destination.exists() or url in _session.cloned_repos
            pluginpath = _git_local_path(url, sparse_paths=sorted(patterns))
            assert pluginpath.exists()
            if updateplugins and existed and url not in checked_urls:
                repos_to_update.append(pluginpath)
        if updateplugins:
            _git_update_many(repos_to_update)

        # The manifest tells us where the documentation and assets are, so the
        # remaining sparse patterns can only be added afterwards.
        sparse_patterns = {url: set(patterns) for url, patterns in manifest_patterns.items()}
        if self.pluginsources:
            for name, pluginsource in self.pluginsources.items():
                try:
                    plugin = self._parse_plugin(name)
                except Exception as e:
                    if stop_on_errors:
                        raise e
                    else:
                        _errormsg(f"Error while parsing plugin definition for '{name}': {e}")
                    continue
                if plugin is None:
                    # no binary for csound >= 7 (message logged at debug level)
                    continue
                self.plugins[name.lower()] = plugin
                sparse_patterns.setdefault(plugin.url, set()).update(
                    _plugin_sparse_patterns(plugin))

        # This also converts existing full clones to sparse checkouts. This is
        # done after all manifests were parsed, since only then do we know all
        # paths needed from a repository shared by several plugins.
        for url, patterns in sparse_patterns.items():
            try:
                _git_make_sparse(_git_local_path(url), sorted(patterns))
            except (OSError, RuntimeError, ValueError) as e:
                _errormsg(f"Could not configure sparse checkout for {url}: {e}")

    def update(self):
        """
        Update all sources and reread the index
        """
        self._parse_index(updateindex=True, updateplugins=True, stop_on_errors=_session.stop_on_errors)
        self.clear_manpage_cache()

    def build_documentation(self,
                            dest: Path | None = None,
                            buildhtml=True,
                            onlyinstalled=False,
                            splitindex=False,
                            minimal=False,
                            sidebar="narrow"
                            ) -> Path:
        """
        Build the documentation for the plugins indexed

        Arguments:
            dest: the destination folder. If not given, it is written to RISSET_ROOT/man (see below)
            buildhtml: if True, build the html manual from the given markdown docs
            onlyinstalled: if True, only the documentation for the plugins/opcodes actually installed
                is generated
            splitindex: if True, generate one index page per plugin (index-<plugin>.md) and make
                the general index link to them instead of listing all opcodes
            minimal: if True, build the html documentation with a minimal mkdocs configuration
                (default mkdocs theme, nav with only the index page) to reduce build time
            sidebar: sidebar style for the html documentation: "narrow" (default),
                "hidden", or "normal" (use the theme default)

        Returns:
            the path where the documentation was placed

        ===========   ===========================================
        Platform      Default docs folder
        ===========   ===========================================
        linux         ~/.local/share/risset/man
        macos         ~/Library/risset/man
        windows       C:/Users/$USERNAME/AppData/Local/risset/man
        ===========   ===========================================
        """
        return _generate_documentation(self, dest=dest, buildhtml=buildhtml,
                                       onlyinstalled=onlyinstalled, splitindex=splitindex,
                                       minimal=minimal, sidebar=sidebar)

    def _parse_plugin(self, pluginname: str) -> Plugin | None:
        pluginsource = self.pluginsources.get(pluginname)
        if pluginsource is None:
            raise KeyError(f"Plugin {pluginname} not known. Known plugins: {self.pluginsources.keys()}")
        manifestpath = pluginsource.manifest_path()
        assert manifestpath.exists()
        with open(manifestpath, encoding="utf-8") as f:
            manifeststr = f.read()
        try:
            _ = json.loads(manifeststr)
        except json.JSONDecodeError as err:
            _errormsg(f"Error while parsing plugin manifest. name={pluginname}, manifest={manifestpath}")
            _print_with_line_numbers(manifeststr)
            raise err
        return pluginsource.read_definition()

    def installed_dlls(self) -> dict[str, tuple[Path, bool]]:
        """
        Returns a dict mapping dll name to (installed_path: str, user_installed: bool)
        """
        cachekey = 'installed_dlls'
        if (db := self._cache.get(cachekey)) is not None:
            assert isinstance(db, dict)
            return db
        user_dlls = user_installed_dlls(pluginspath=self.user_plugins_path)
        system_dlls = system_installed_dlls()
        db = {}
        for dll in user_dlls:
            db[dll.name] = (dll, True)
        for dll in system_dlls:
            db[dll.name] = (dll, False)
        assert isinstance(db, dict)
        self._cache[cachekey] = db
        return db

    def _invalidate_installed(self) -> None:
        """
        Invalidate cached data derived from the set of installed plugins.

        Called after installing or uninstalling a plugin. Other session
        caches (csound/git binary, plugins paths, etc.) are not affected
        """
        for key in ('installed_dlls', 'defined_opcodes', 'opcodes_by_name'):
            self._cache.pop(key, None)
        for key in [k for k in _session.cache if k.startswith('system_installed_dlls_')]:
            _session.cache.pop(key)

    def installed_path_for_dll(self, binary: str) -> tuple[Path | None, bool]:
        """
        Get the installed path for a given plugin binary

        Returns (path to dll, user_installed). If not installed returns (None, False). A user installed
        dll has priority over system installed

        Args:
            binary: the name of the plugin binary, WITH extension (libfoo.so, libfoo.dll, etc)

        Returns:
            A tuple (path to the actual file or None if not found, True if this is inside the user plugins path)
        """
        dlldb = self.installed_dlls()
        assert isinstance(dlldb, dict)
        if binary in dlldb:
            path, userinstalled = dlldb[binary]
            return path, userinstalled
        return None, False

    def installed_manifests_path(self) -> Path:
        """
        Returns the path to were installation manifests are saved in this system

        Creates the path if it doesn't exist already
        """
        path = RISSET_ROOT / "installed-manifests"
        if not path.exists():
            path.mkdir(parents=True)
        return path

    def installed_manifests(self) -> list[Path]:
        """
        Return a list of all installed manifests
        """
        path = self.installed_manifests_path()
        manifests = list(path.glob("*.json"))
        return manifests

    def plugin_installed_path(self, plugin: Plugin) -> Path | None:
        """
        Returns the path to the plugin's dll

        If the plugin is not installed or the binary is not found
        returns None
        """
        binary = plugin.find_binary()
        if not binary:
            _debug(f"No binary found for plugin {plugin.name}")
            return None

        binfile = binary.binary_filename()
        dll, _ = self.installed_path_for_dll(binfile)
        return dll

    def is_plugin_installed(self, plugin: Plugin) -> bool:
        """
        Is the given plugin installed?

        A plugin is considered installed when the binary for the current
        platform and Csound version is present in one of the plugin search
        paths.

        Arguments:
            plugin: the plugin to query

        Returns:
            True if the plugin's binary is installed
        """
        binary = plugin.find_binary()
        if not binary:
            _debug(f"No matching binary for plugin {plugin.name}")
            return False

        binfile = binary.binary_filename()
        if not binfile:
            return False
        dll, _ = self.installed_path_for_dll(binfile)
        if dll is None:
            _debug(f"installed path for dll '{binfile}' was not found")
            return False
        return True

    def _find_manpage_source(self, opcode: str) -> tuple[Plugin, Path] | None:
        """
        Find the plugin that defines the given opcode and the path to its
        markdown manpage

        Returns:
            a tuple (plugin, path to the manpage file), or None if the opcode
            is not known or has no manpage
        """
        for plugin in self.plugins.values():
            if opcode in plugin.opcodes:
                path = plugin.manpage(opcode)
                if path is not None:
                    return plugin, path
        return None

    def find_manpage(self, opcode: str, markdown=True) -> Path | None:
        """
        Find the man page for the given opcode

        If markdown is True, search for the .md file, otherwise search the
        html documentation

        Args:
            opcode: the name of the opcode
            markdown: if True, return the markdown file of the opcode, otherwise
                returns the path to the .html file generated from it
        """
        if not markdown:
            docfolder = Path(RISSET_GENERATED_DOCS)
            if not docfolder.exists():
                _errormsg("Documentation needs to be generated first (see `risset makedocs`)")
                return None
            htmlpage = docfolder / "site" / "opcodes" / (opcode + ".html")
            if not htmlpage.exists():
                _errormsg(f"No html page found. Path: {htmlpage}")
                return None
            return htmlpage
        else:
            source = self._find_manpage_source(opcode)
            if source is None:
                _errormsg(f"Opcode {opcode} not found")
                return None
            return source[1]

    def installed_plugin_info(self, plugin: Plugin) -> InstalledPluginInfo | None:
        """
        Returns an InstalledPluginInfo if found, None otherwise
        """
        binary = plugin.find_binary()
        if not binary:
            # _debug(f"Plugin {plugin.name} has no binary for this platform and/or csound version"
            #        f". Binaries: {plugin.binaries}")
            return None
        binfile = binary.binary_filename()
        dll, _ = self.installed_path_for_dll(binfile)
        if not dll:
            return None

        installed_version = UNKNOWN_VERSION
        installed_manifest_path = None

        for manifest in self.installed_manifests():
            pluginkey = manifest.name.split(".")[0]
            name, version = _parse_pluginkey(pluginkey)
            if name == plugin.name:
                try:
                    result = _load_installation_manifest(manifest)
                except Exception as e:
                    _errormsg(f"Could not load installation manifest for plugin {plugin.name}, skipping. "
                              f"Original error: {e}")
                    continue
                installed_version = result['version']
                installed_manifest_path = manifest
                break

        out = InstalledPluginInfo(
            name=plugin.name,
            dllpath=dll,
            versionstr=installed_version,
            installed_in_system_folder=str(dll.parent) == str(system_plugins_path()),
            installed_manifest_path=installed_manifest_path
        )
        return out

    def get_plugin_dll(self,
                       plugin: Plugin,
                       platformid: str = '',
                       csound_version: int = 0,
                       check_mimetype=True
                       ) -> Path:
        """
        Returns the path to the binary as defined in the manifest

        If needed, downloads the file pointed by a url and extracts it if compressed,
        to a temporary location. If the plugin includes the binary within its repository
        then the local path of the cloned repository is returned

        Args:
            plugin: the plugin which defines which binary to get
            platformid: the platform for which to get the binary. If not given, use the
                current platform. This argument is provided to test the downloading and
                extracting methods locally.
            csound_version: the csound version to find a plugin dll for.

        Returns:
            the path of the binary.
        """
        if not isinstance(plugin, Plugin):
            raise TypeError(f"Expected Plugin, got {type(plugin).__name__}")
        if not platformid:
            platformid = _session.platformid
        if not csound_version:
            csound_version = _session.csound_version
        bindef = plugin.find_binary(platformid=platformid, csound_version=csound_version)
        if not bindef:
            available = ", ".join(plugin.available_binaries())
            raise PlatformNotSupportedError(
                f"No binary defined for platform {platformid} / {csound_version}."
                f" Available platforms for {plugin.name}: {available}")
        # The binary defines a url / path under the "url" key. Both can be a
        # binary (a .so, .dll, .dylib file) or a .zip file. In this latter case,
        # the key "extractpath" needs to be defined, in which case it points to
        # the relative path to the binary inside the compressed file

        # The manifest defines a path. If it is relative, it is relative to the
        # manifest itself.
        if _is_url(bindef.url):
            path = _download_file(bindef.url)
        else:
            # url points to a local file, relative to the manifest
            path = plugin.resolve_path(bindef.url)
        _debug(f"get_plugin_dll: resolved path = {str(path)}")
        if not path.exists():
            raise IOError(f"Binary not found. Given path was: {str(path)}")

        if check_mimetype:
            errormsg = _check_mimetype(path)
            if errormsg:
                # Check if it is a "Not Found" message from github downloads
                with open(path, "r") as f:
                    line = f.readline()
                    if line.strip() == "Not Found":
                        raise RuntimeError(f"The downloaded file {path} is not a zip file. The url ('{bindef.url}') pointed to an invalid file")
                raise RuntimeError(f"The downloaded file {path} has an incorrect mimetype: {errormsg}")

        if path.suffix in ('.so', '.dll', '.dylib'):
            return path
        elif path.suffix == '.zip':
            if not bindef.extractpath:
                raise SchemaError(
                    f"The binary definition for {plugin.name} has a compressed url {bindef.url}"
                    f" but does not define an `extractpath` attribute to locate the "
                    f"binary within the compressed file")
            try:
                return _zip_extract_file(path, bindef.extractpath)
            except Exception as e:
                raise RuntimeError(f"Error while extracting {bindef.extractpath} from zip {str(path)}: {e}")
        else:
            raise SchemaError(f"Suffix {path.suffix} not supported in url: {bindef.url}")

    def opcodes_by_name(self) -> dict[str, Opcode]:
        """
        Returns a dict mapping opcodename to an Opcode definition
        """
        cachekey = 'opcodes_by_name'
        out = self._cache.get(cachekey)
        if out is not None:
            assert isinstance(out, dict)
            return out
        out = {opcode.name: opcode
               for opcode in self.defined_opcodes()}
        self._cache[cachekey] = out
        return out

    def _manpage_cachefile(self, plugin: Plugin, opcode: str) -> Path:
        """
        The path to the cached parse for the manpage of the given opcode,
        as defined by the given plugin
        """
        name = f"{plugin.name.lower()}__{opcode.lower()}.pickle"
        return _MANPAGES_CACHE_DIR / name

    def _cached_manpage(self, plugin: Plugin, opcode: str, manpage: Path) -> ManPage | None:
        """
        Parse the given manpage, using a per-opcode cache on disk

        The cache is validated against the source file's modification time, so
        it is automatically invalidated when the manpage changes (e.g. after
        updating the plugin repositories). Only the parsed values are stored,
        not the whole index, so the installed state of the plugins is always
        recomputed from scratch.
        """
        import pickle
        cachefile = self._manpage_cachefile(plugin, opcode)
        try:
            src_mtime = manpage.stat().st_mtime
        except OSError:
            return _manpage_parse(manpage, opcode)
        if cachefile.exists():
            try:
                with open(cachefile, "rb") as f:
                    cached_mtime, cached = pickle.load(f)
                if cached_mtime == src_mtime and isinstance(cached, ManPage) and hasattr(cached, 'example'):
                    return cached
            except Exception as e:
                _debug(f"Discarding invalid manpage cache for {opcode}: {e}")
        parsed = _manpage_parse(manpage, opcode)
        if parsed is not None:
            cachefile.parent.mkdir(parents=True, exist_ok=True)
            try:
                with open(cachefile, "wb") as f:
                    pickle.dump((src_mtime, parsed), f)
            except Exception as e:
                _debug(f"Could not cache manpage for {opcode}: {e}")
        return parsed

    def parse_manpage(self, opcode: str) -> ManPage | None:
        """
        Parse the manual page for a given opcode

        The parsed manpage is cached on disk (one file per opcode) so that
        parsing is only done once per manpage version.

        Args:
            opcode: opcode name

        Returns:
            a ManPage, if a manpage was found for the opcode, or None
        """
        source = self._find_manpage_source(opcode)
        if source is None:
            return None
        plugin, manpage = source
        return self._cached_manpage(plugin, opcode, manpage)

    def defined_opcodes(self) -> list[Opcode]:
        """
        Returns a list of opcodes
        """
        _debug(f"Defined opcodes, {self.user_plugins_path=}")
        cachekey = 'defined_opcodes'
        cached = self._cache.get(cachekey)
        if cached is not None:
            assert isinstance(cached, list)
            return cached
        opcodes = []
        for plugin in self.plugins.values():
            pluginstalled = self.is_plugin_installed(plugin)
            for opcodename in plugin.opcodes:
                manpage = self.parse_manpage(opcodename)
                if not manpage:
                    _errormsg(f"No manpage for opcode {opcodename}!")
                opcodes.append(Opcode(name=opcodename, plugin=plugin.name, installed=pluginstalled,
                                      abstract=manpage.abstract if manpage else '?',
                                      syntaxes=manpage.syntaxes if manpage else [],
                                      is_gen=manpage.is_gen if manpage else False))
        opcodes.sort(key=lambda opc: opc.name.lower())
        self._cache[cachekey] = opcodes
        return opcodes

    def clear_manpage_cache(self) -> None:
        """
        Remove the cached parsed manpages from disk

        The cache is normally invalidated automatically when the source
        manpage changes, but this method can be used to force a rebuild
        (e.g. after updating the plugin sources)
        """
        if _MANPAGES_CACHE_DIR.exists():
            _debug(f"Clearing manpage cache: {_MANPAGES_CACHE_DIR}")
            _rm_dir(_MANPAGES_CACHE_DIR)

    def install_plugin(self, plugin: Plugin) -> ErrorMsg | None:
        """
        Install the given plugin

        Args:
            plugin: the plugin to install

        Returns:
            None if ok, an ErrorMsg if failed

        Example
        =======

            >>> import risset
            >>> idx = risset.MainIndex(update=True)
            >>> pluginpoly = idx.plugins['poly']
            >>> idx.install_plugin(pluginpoly)
        """
        if not isinstance(plugin, Plugin):
            raise TypeError(f"Expected Plugin, got {type(plugin).__name__}")
        platformid = _session.platformid
        try:
            # This method will download and extract the plugin if necessary
            plugin_binary_path = self.get_plugin_dll(plugin)
        except PlatformNotSupportedError as e:
            return ErrorMsg(f"Platform '{platformid}' not supported for plugin '{plugin.name}': {e}")
        except RuntimeError as e:
            return ErrorMsg(f"Error while getting plugin dll (plugin: {plugin.name}): {e}")
        except SchemaError as e:
            return ErrorMsg(f"The plugin definition for {plugin.name} has errors: {e}")

        installpath = self.user_plugins_path
        installpath.mkdir(parents=True, exist_ok=True)
        _debug("User plugins path: ", installpath.as_posix())
        _debug("Downloaded dll for plugin: ", plugin_binary_path.as_posix())
        try:
            shutil.copy(plugin_binary_path.as_posix(), installpath.as_posix())
        except IOError as e:
            _debug(f"Tried to copy {plugin_binary_path.as_posix()} to {installpath.as_posix()} but failed")
            _debug(str(e))
            return ErrorMsg("Could not copy the binary to the install path")

        installed_path = installpath / plugin_binary_path.name
        if not installed_path.exists():
            return ErrorMsg(f"Installation of plugin {plugin.name} failed, binary was not found in "
                            f"the expected path: {installed_path.as_posix()}")

        self._invalidate_installed()

        # On macOS the plugin binaries are shipped unsigned and, on Apple
        # Silicon, the kernel refuses to load unsigned code, so csound would
        # never load the plugin. Ad-hoc code-sign the installed binary:
        # installing must yield a usable plugin.
        if platformid.startswith('macos'):
            if shutil.which('codesign'):
                _debug(f"Code-signing installed plugin '{installed_path.as_posix()}'")
                macos_codesign([installed_path.as_posix()])
            else:
                _debug("The 'codesign' tool was not found, the installed plugin "
                       "could not be code-signed")

        # Install assets, if any
        assetfiles = []
        if plugin.assets:
            for asset in plugin.assets:
                if asset.platform == 'all' or asset.platform == platformid:
                    _debug(f"Installing asset {asset.identifier()}")
                    assetfiles.extend(self.install_asset(asset, plugin.name))

        # install manifest
        manifest_path = self.installed_manifests_path() / f"{plugin.name}.json"
        manifest = _make_install_manifest(plugin, assetfiles=assetfiles)
        try:
            manifest_json = json.dumps(manifest, indent=True)
        except Exception as e:
            _errormsg(f"install_plugin: json error while saving manifest: {e}")
            _errormsg(f"   manifest was: \n{manifest}")
            return ErrorMsg("Error when dumping manifest to json")

        binarydef = plugin.find_binary()
        if binarydef and binarydef.post_install_script:
            script = plugin.resolve_path(binarydef.post_install_script)
            _subproc_call(script.as_posix(), shell=True)

        with open(manifest_path.as_posix(), "w", encoding="utf-8") as f:
            f.write(manifest_json)
        _debug(f"Saved manifest for plugin {plugin.name} to {manifest_path}")

        # no errors
        return None

    def _select_plugins(self,
                        installed_only=False,
                        upgradeable_only=False,
                        require_binary=False,
                        platformid: str = '',
                        csound_version: int = 0,
                        ) -> list[tuple[Plugin, InstalledPluginInfo | None, Binary | None]]:
        """
        Return the plugins which pass the given filters

        Returns:
            a list of tuples (plugin, installation info or None, matching binary
            or None), in the order the plugins are defined in the index
        """
        if not platformid:
            platformid = _session.platformid
        if not csound_version:
            csound_version = _session.csound_version

        selected = []
        for plugin in self.plugins.values():
            if not isinstance(plugin, Plugin):
                raise TypeError(f"Expected Plugin, got {type(plugin).__name__}")
            info = self.installed_plugin_info(plugin)
            installed = info is not None
            if installed_only and not installed:
                continue
            if upgradeable_only and (not info or info.versiontuple == (0, 0, 0) or
                                     plugin.versiontuple <= info.versiontuple):
                continue
            bindef = plugin.find_binary(platformid=platformid, csound_version=csound_version)
            if require_binary and bindef is None:
                continue
            selected.append((plugin, info, bindef))
        return selected

    def list_plugins_as_dict(self, installed=False, all=False) -> dict:
        """
        List plugins as a dict

        Args:
            installed: include only installed plugins
            all: if False, filter out any plugin which does not have a binary
                for the current platform/csound version
        """
        d = {}
        for plugin, info, binary in self._select_plugins(installed_only=installed,
                                                         require_binary=not all):
            plugdict: dict[str, Any] = {'version': plugin.version}
            if info:
                plugdict['installed'] = True
                plugdict['installed-version'] = info.versionstr
                plugdict['path'] = info.dllpath.as_posix()
            else:
                plugdict['installed'] = False
                plugdict['available'] = binary is not None

            plugdict['opcodes'] = plugin.opcodes
            plugdict['url'] = plugin.url
            plugdict['short_description'] = plugin.short_description
            plugdict['long_description'] = plugin.long_description
            plugdict['author'] = plugin.author
            d[plugin.name] = plugdict
        return d

    def available_plugins(self, platformid: str = '', csound_version: int = 0, installed_only=False,
                          not_installed_only=False
                          ) -> list[Plugin]:
        if not platformid:
            platformid = _session.platformid

        if not csound_version:
            csound_version = _session.csound_version

        plugins = []
        for plugin in self.plugins.values():
            if plugin.find_binary(platformid=platformid, csound_version=csound_version):
                if installed_only and not self.is_plugin_installed(plugin):
                    continue
                elif not_installed_only and self.is_plugin_installed(plugin):
                    continue
                plugins.append(plugin)
        return plugins

    @staticmethod
    def _format_plugin(plugin: Plugin, info: InstalledPluginInfo | None,
                       bindef: Binary | None, *, oneline: bool, leftcolwidth: int,
                       descr_max_width: int, platform: str, csoundversion: int
                       ) -> tuple[str, list[str]]:
        """
        Format one row of the plugin listing

        Returns:
            a tuple (main line, extra lines)
        """
        data = []
        extra_lines = []
        if info:
            if info.versionstr == UNKNOWN_VERSION:
                data.append(_colorize("manual", 'yellow'))
            else:
                if oneline:
                    data.append(_colorize(info.versionstr, 'green'))
                else:
                    data.append(_colorize(f"installed: {info.versionstr}", 'green'))
            if not info.installed_in_system_folder and not oneline:
                extra_lines.append(_colorize(f"Path: {info.dllpath}", 'faint'))
        status = "[" + ", ".join(data) + "]" if data else ""
        descr = plugin.short_description
        if not bindef:
            available_binaries = ', '.join(plugin.available_binaries())
            extra_lines.append(_colorize(f"-- No binaries for {platform}/{csoundversion}", 'yellow'))
            extra_lines.append(_colorize(f"   Available binaries: {available_binaries}", 'yellow'))
        if oneline and len(descr) > descr_max_width:
            descr = descr[:descr_max_width] + "…"
        descr = _colorize(descr, 'faint')
        installed = info is not None
        symbol = _colorize("*", 'green') if installed else _colorize("-", 'faint')
        namestyle = '*cyan*' if installed else 'bold'
        version = f" /{plugin.version}"
        padding = " " * max(0, leftcolwidth - len(plugin.name) - len(version))
        namecol = f"{_colorize(plugin.name, namestyle)}{version}{padding}"
        return f"{symbol} {namecol} | {descr} {status}", extra_lines

    def list_plugins(self, installed=False, nameonly=False, leftcolwidth=20,
                     oneline=False, upgradeable=False, header=True, available=True
                     ) -> bool:
        """
        Print a list of the available plugins

        Args:
            installed: only list plugins which are installed
            nameonly: display only the name of the plugin
            leftcolwidth: the width of the left column (plugin name and version)
            oneline: use one line per plugin
            upgradeable: display only plugins which need to be upgraded
            header: print a header
            available: if True, list only plugins with a binary available
                for the current platform/csound version
        """
        width, height = _termsize()
        descr_max_width = width - 36
        if upgradeable:
            installed = True
        platform = _session.platformid
        csoundversion = _session.csound_version

        if header:
            print(f"Csound Version: {csoundversion}")
            print()

        for plugin, info, bindef in self._select_plugins(
                installed_only=installed,
                upgradeable_only=upgradeable,
                require_binary=available,
                platformid=platform,
                csound_version=csoundversion):
            if nameonly:
                print(plugin.name)
                continue
            line, extra_lines = self._format_plugin(
                plugin, info, bindef, oneline=oneline, leftcolwidth=leftcolwidth,
                descr_max_width=descr_max_width, platform=platform, csoundversion=csoundversion)
            print(line)
            for extra in extra_lines:
                print(" " * leftcolwidth + "   |   ", extra)
        print()
        return True

    def show_plugin(self, pluginname: str, binary_url=False) -> bool:
        """
        Show info about a plugin

        Returns True on success
        """
        plugdef = self.plugins.get(pluginname.lower())
        if plugdef is None:
            _errormsg(f"Plugin '{pluginname}' unknown\n"
                      f"Known plugins: {', '.join(self.plugins.keys())}")
            return False
        info = self.installed_plugin_info(plugdef)
        c = _colorize
        print("\n"
              f"{c('Plugin        :', 'bold')} {c(plugdef.name, '*cyan*')}    \n"
              f"{c('Author        :', 'bold')} {plugdef.author} ({plugdef.email}) \n"
              f"{c('URL           :', 'bold')} {c(plugdef.url, '_blue_')}     \n"
              f"{c('Version       :', 'bold')} {c(plugdef.version, 'yellow')} \n"
              )
        if info:
            manifest = (info.installed_manifest_path.as_posix() if info.installed_manifest_path
                        else 'No manifest (installed manually)')
            print(f"{c('Installed     :', 'bold')} {c(info.versionstr, 'green')} (path: {info.dllpath.as_posix()}) \n"
                  f"{c('Manifest      :', 'bold')} {manifest}")
        else:
            print(f"{c('Installed     :', 'bold')} {c('No', 'red')}")
        print(f"{c('Abstract      :', 'bold')} {plugdef.short_description}")
        if plugdef.long_description.strip():
            print(c('Description:', 'bold'))
            for line in textwrap.wrap(plugdef.long_description, 72):
                print(" " * 3, line)
        print(c('Opcodes:', 'bold'))
        opcstrs = textwrap.wrap(", ".join(c(opcode, 'green') for opcode in plugdef.opcodes), 72)
        for s in opcstrs:
            print("   ", s)

        if plugdef.binaries:
            print(c('Binaries:', 'bold'))
            for binary in plugdef.binaries:
                if not binary_url:
                    print(f"    * {binary.platform}/csound{binary.csound_version}")
                else:
                    url = binary.url
                    if binary.extractpath:
                        url += "/" + binary.extractpath
                    print(f"    * {binary.platform}/csound{binary.csound_version}, {url}")

        if plugdef.assets:
            print(c('Assets:', 'bold'))
            for asset in plugdef.assets:
                print(f"    * identifier: {_abbrev(asset.identifier(), 70)}\n"
                      f"      source: {asset.source}\n"
                      f"      patterns: {', '.join(asset.patterns)}\n"
                      f"      platform: {asset.platform}")
        print()
        return True

    def uninstall_plugin(self, plugin: Plugin, removeassets=True) -> None:
        """
        Uninstall the given plugin

        This operation also removes the installation manifest, if the
        plugin was installed via risset. Plugins installed in the
        system's directory need to be removed manually.

        Raises RuntimeError if the plugin is not installed or is installed
        in the system's folder.

        Args:
            plugin: the plugin to uninstall
            removeassets: if True, removes the assets installed by this plugin
        """
        info = self.installed_plugin_info(plugin)
        if not info:
            raise RuntimeError(f"Plugin {plugin.name} is not installed")
        if not info.dllpath.exists():
            raise RuntimeError(f"Could not find binary for plugin {plugin.name}. "
                               f"Declared binary: {info.dllpath.as_posix()}")
        if info.installed_in_system_folder:
            raise RuntimeError(f"Plugin is installed in the system folder and needs to"
                               f" be removed manually. Path: {info.dllpath.as_posix()}")
        os.remove(info.dllpath.as_posix())
        if info.dllpath.exists():
            raise RuntimeError(f"Attempted to remove {info.dllpath.as_posix()}, but failed")
        self._invalidate_installed()
        manifestpath = info.installed_manifest_path
        if not re.fullmatch(r'[A-Za-z0-9._-]+', plugin.name):
            raise ValueError(f"Refusing to uninstall plugin with unsafe name: {plugin.name!r}")
        assetsfolder = RISSET_ASSETS_PATH / plugin.name
        if manifestpath and manifestpath.exists():
            installed_manifest = _load_installation_manifest(manifestpath)
            assetfiles = installed_manifest.get('assetfiles', [])
            if removeassets and assetsfolder.exists():
                _debug(f"Removing assets for plugin {plugin.name}: {assetfiles}")
                assetsresolved = assetsfolder.resolve()
                for assetfile in assetfiles:
                    if not assetfile or ".." in Path(assetfile).parts or Path(assetfile).is_absolute():
                        raise ValueError(f"Refusing to remove escaping asset path: {assetfile!r}")
                    assetfullpath = (assetsresolved / assetfile)
                    if not assetfullpath.resolve().is_relative_to(assetsresolved):
                        raise RuntimeError(f"Asset path escapes assets folder: {assetfile!r}")
                    try:
                        os.remove(assetfullpath)
                    except FileNotFoundError:
                        _debug(f"Asset file already gone: {assetfullpath}")
                remainingassets = list(assetsfolder.glob("*"))
                if remainingassets:
                    _info(f"There are remaining assets in the folder {assetsfolder}: "
                          f"{', '.join(p.as_posix() for p in remainingassets)}")
                    _info("... They will be removed")
                _rm_dir(assetsfolder)
            os.remove(manifestpath.as_posix())

    def install_asset(self, asset: Asset, prefix: str) -> list[str]:
        """
        Install an Asset under a given prefix

        Args:
            asset: the Asset to install
            prefix: the prefix to install it under.

        Returns:
            a list of installed file names (only the filename, not the
            absolute path, the destination path is RISSET_ASSETS_PATH / prefix)
        """
        if not prefix or not re.fullmatch(r'[A-Za-z0-9._-]+', prefix):
            raise ValueError(f"Refusing to install asset under unsafe prefix: {prefix!r}")
        destination_folder = RISSET_ASSETS_PATH / prefix
        sources = asset.retrieve()
        destination_folder.mkdir(parents=True, exist_ok=True)
        for source in sources:
            _debug(f"Copying asset {source} to {destination_folder}")
            if source.is_dir():
                shutil.copytree(source, destination_folder / source.name,
                                symlinks=False, dirs_exist_ok=True)
            else:
                shutil.copy(source, destination_folder)
        return [f.name for f in sources]

    def generate_opcodes_xml(self) -> str:
        """
        Generates xml following the scheme of the manual's opcodes.xml

        This can be used by frontends to generate help for all csound opcodes

        <?xml version="1.0" encoding="UTF-8"?>
        <opcodes>
          <category name="Orchestra Syntax:Header">
            <opcode>
              <desc>Sets the value of 0 decibels using full scale amplitude.</desc>
              <synopsis>
                <opcodename>0dbfs</opcodename> = iarg
              </synopsis>
            </opcode>
            <opcode>
              <desc>An oscillator which takes tonality and brightness as arguments.</desc>
              <synopsis>ares <opcodename>hsboscil</opcodename> kamp, ktone, kbrite, ibasfreq, iwfn, ioctfn \
               [, ioctcnt] [, iphs]
              </synopsis>
            </opcode>
            ...
          </category>
          ...
        </opcodes>
        """
        from xml.sax.saxutils import escape as _xml_escape, quoteattr as _xml_quoteattr
        lines = []
        indentwidth = 2

        def _(s, indent=0):
            if indent > 0:
                s = (" "*(indent*indentwidth)) + s
            lines.append(s)

        _('<?xml version="1.0" encoding="UTF-8"?>')
        _('<opcodes>')
        # For now, gather all opcodes belonging to one plugin under the same category. Later we can
        # enforce that each plugin defines a category in their manpage
        opcodes = self.opcodes_by_name()
        for plugin in self.plugins.values():
            _(f'<category name="External Plugin:{plugin.name}">', 1)
            for opcodename in plugin.opcodes:
                opcode = opcodes.get(opcodename)
                if not opcode:
                    continue
                if opcode.is_gen:
                    # GEN routines (e.g. `f1 0 4096 "lorenz" ...`) are not opcodes
                    _debug(f"Skipping GEN routine {opcodename}")
                    continue
                manpage = self.parse_manpage(opcodename)
                if not manpage:
                    _errormsg(f"No manpage found for opcode {opcodename}, skipping")
                    continue
                if not manpage.syntaxes:
                    _errormsg(manpage.syntax_error
                              or f"No syntaxes found for opcode {opcodename}, skipping")
                    continue
                _(f"<opcode name={_xml_quoteattr(opcodename)}>", 2)
                _(f"<desc>{_xml_escape(manpage.abstract)}</desc>", 3)
                for syntax in manpage.syntaxes:
                    escaped_opcodename = _xml_escape(opcodename)
                    syntax = _xml_escape(syntax)
                    syntax = syntax.replace(escaped_opcodename,
                                            f"<opcodename>{escaped_opcodename}</opcodename>")
                    _(f"<synopsis>{syntax}</synopsis>", 3)
                _("</opcode>", 2)
            _('</category>', 1)
        _('</opcodes>')
        return "\n".join(lines)


###############################################################
#                        Documentation                        #
###############################################################


def _is_package_installed(pkg: str) -> bool:
    import importlib.util
    return importlib.util.find_spec(pkg) is not None


def _call_mkdocs(folder: Path, *args: str) -> None:
    _debug(f"Rendering docs via mkdocs in {folder}")
    t = time.perf_counter()
    ret = subprocess.call([sys.executable, "-m", "mkdocs"] + list(args), cwd=str(folder))
    _debug(f"mkdocs {' '.join(args)} took {time.perf_counter() - t:.2f}s")
    if ret != 0:
        raise RuntimeError(f"mkdocs {' '.join(args)} failed with exit code {ret}")


def _is_mkdocs_installed() -> bool:
    return _is_package_installed("mkdocs") or shutil.which("mkdocs") is not None


_MINIMAL_MKDOCS_CSS = """\
/* The shared syntax-highlighting.css sets a bright blue body background
   (intended for the readthedocs theme, which paints its content area on top
   of it). With the default mkdocs theme this makes links unreadable, so
   restore a light background. This file is loaded after the theme's own
   stylesheet and after syntax-highlighting.css.
 */
body {
    background: #ffffff;
    color: #333333;
}
"""

# Width of the readthedocs navigation sidebar. The theme's own stylesheet uses
# 300px; a narrower sidebar leaves more room for the documentation content.
_SIDEBAR_WIDTH = "240px"

# Narrower share of the Bootstrap grid used by the built-in mkdocs theme
# (its default is col-md-3 / col-md-9, i.e. 25% / 75%).
_MKDOCS_THEME_SIDEBAR_WIDTH = "20%"
_MKDOCS_THEME_CONTENT_WIDTH = "80%"


_SIDEBAR_CHOICES = ("narrow", "hidden", "normal")


def _sidebar_css(sidebar: str = "narrow") -> str:
    """
    Return CSS overriding the navigation sidebar for the readthedocs theme
    and the built-in mkdocs theme.

    The sidebar style can be "narrow" (default), "hidden" (hide the sidebar and
    use the full width of the page), or "normal" (leave the theme default
    untouched).
    """
    if sidebar not in _SIDEBAR_CHOICES:
        raise ValueError(f"Unknown sidebar style {sidebar!r}, expected one of {_SIDEBAR_CHOICES}")
    if sidebar == "normal":
        return ""
    if sidebar == "hidden":
        return textwrap.dedent(f"""\
            /* Added by risset: hide the navigation sidebar, the prev/next
               footer navigation and use the full width. */
            .wy-nav-side,
            .wy-nav-top,
            .bs-sidebar,
            .col-md-3,
            .rst-versions,
            .rst-footer-buttons {{
                display: none !important;
            }}
            .wy-nav-content-wrap {{
                margin-left: 0 !important;
            }}
            .col-md-9 {{
                flex: 0 0 auto;
                width: 100% !important;
            }}
            """)
    return textwrap.dedent(f"""\
        /* Added by risset: use a narrower navigation sidebar. */
        @media screen and (min-width: 769px) {{
            .wy-nav-side {{
                width: {_SIDEBAR_WIDTH};
            }}
            .wy-nav-content-wrap {{
                margin-left: {_SIDEBAR_WIDTH};
            }}
        }}
        @media (min-width: 768px) {{
            .col-md-3 {{
                flex: 0 0 auto;
                width: {_MKDOCS_THEME_SIDEBAR_WIDTH};
            }}
            .col-md-9 {{
                flex: 0 0 auto;
                width: {_MKDOCS_THEME_CONTENT_WIDTH};
            }}
        }}
        """)


def _mkdocs_config() -> str:
    """
    Return the default mkdocs configuration shipped with risset
    """
    import importlib.resources
    resource = importlib.resources.files("risset") / "data" / "mkdocs.yml"
    if not resource.is_file():
        raise IOError(f"mkdocs configuration not found in the risset package: {resource}")
    return resource.read_text(encoding="utf-8")


def _minimal_mkdocs_config() -> str:
    """
    Return a minimal mkdocs configuration used by `risset makedocs --minimal`

    It uses the default mkdocs theme and a nav with only the index page, which
    avoids the expensive rendering of the full navigation tree into every
    page, while still building all opcode pages (they remain reachable through
    the links in the index). A small extra stylesheet fixes the body background
    set by syntax-highlighting.css, which is not suited to this theme.
    """
    return textwrap.dedent("""\
        site_name: Plugins (risset)
        theme:
          name: mkdocs
          highlightjs: false
        extra_css:
          - css/syntax-highlighting.css
          - css/minimal.css
          - css/sidebar.css
        markdown_extensions:
          - codehilite:
              guess_lang: false
              use_pygments: true
          - admonition
        use_directory_urls: false
        nav:
          - Home: index.md
        """)


def _generate_documentation(index: MainIndex,
                            dest: Path | None = None,
                            buildhtml=True,
                            onlyinstalled=False,
                            opcodesxml: Path | None = None,
                            splitindex=False,
                            minimal=False,
                            sidebar="narrow"
                            ) -> Path:
    """
    Generate documentation for the plugins

    Args:
        index: the main index
        dest: the path where to put the "docs" folder
        buildhtml: if True, call mkdocs to build html documentation
        onlyinstalled: if True, only generate docs for installed plugins
        opcodesxml: if given, generate an opcodes.xml compatible file with the opcodes syntax and
            description and saves it at the given path
        splitindex: if True, generate one index page per plugin (index-<plugin>.md) and make
            the general index link to them instead of listing all opcodes
        minimal: if True, build the html documentation with a minimal mkdocs configuration
            (default mkdocs theme, nav with only the index page) to reduce build time
        sidebar: sidebar style for the html documentation: "narrow" (default),
            "hidden", or "normal" (use the theme default)

    Raises RuntimeExce
    """
    if dest is None:
        dest = RISSET_GENERATED_DOCS
    t = time.perf_counter()
    _compile_docs(index=index, dest=dest / "docs", makeindex=True,
                  onlyinstalled=onlyinstalled, splitindex=splitindex)
    _debug(f"Documentation compiled in {time.perf_counter() - t:.2f}s")
    (dest / "docs" / "css" / "sidebar.css").write_text(_sidebar_css(sidebar), encoding="utf-8")

    if opcodesxml:
        t = time.perf_counter()
        xmlstr = index.generate_opcodes_xml()
        Path(opcodesxml).write_text(xmlstr, encoding="utf-8")
        _debug(f"opcodes.xml generated in {time.perf_counter() - t:.2f}s")

    if buildhtml:
        if not _is_mkdocs_installed():
            raise RuntimeError("mkdocs is needed to build the html documentation. Install it via 'pip install mkdocs'")

        if minimal:
            cssdir = dest / "docs" / "css"
            cssdir.mkdir(parents=True, exist_ok=True)
            (cssdir / "minimal.css").write_text(_MINIMAL_MKDOCS_CSS, encoding="utf-8")
            (dest / "mkdocs.yml").write_text(_minimal_mkdocs_config(), encoding="utf-8")
        else:
            (dest / "mkdocs.yml").write_text(_mkdocs_config(), encoding="utf-8")
        _call_mkdocs(dest, "build")

    return dest


_DOCS_CSS_OVERRIDES = """\
/* Added by risset: do not underline links in the generated documentation.
   This file is loaded by every generated site, independently of the theme. */
a,
a:hover,
a:focus,
a:active,
a:visited {
    text-decoration: none !important;
}
"""


def _syntax_highlighting_css() -> str:
    """
    Return the syntax highlighting stylesheet shipped with risset
    """
    import importlib.resources
    resource = importlib.resources.files("risset") / "data" / "syntax-highlighting.css"
    if not resource.is_file():
        raise IOError(f"syntax highlighting css not found in the risset package: {resource}")
    return resource.read_text(encoding="utf-8")


def _docs_add_plugin_link(text: str, pluginname: str) -> str:
    """
    Insert a link back to the plugin index below the title of a manpage.

    The inserted line is `Defined in [<pluginname>](../index-<pluginname>.md)`,
    placed after the first level-1 heading and before the rest of the content
    (in particular before the "Abstract" section).
    """
    link = f"Defined in [{pluginname}](../index-{pluginname}.md)"
    lines = text.splitlines()
    title_index = next((i for i, line in enumerate(lines) if line.startswith("# ")), None)
    if title_index is None:
        return link + ("\n\n" + text if text else "\n")
    before = lines[:title_index + 1]
    after = lines[title_index + 1:]
    while after and not after[0].strip():
        after.pop(0)
    body = before + ["", link]
    if after:
        body.extend(["", *after])
    return "\n".join(body) + ("\n" if text.endswith("\n") else "")


def _compile_docs(index: MainIndex, dest: Path, makeindex=True,
                  onlyinstalled=False, splitindex=False) -> None:
    """
    Gather all manpages and generate a mkdocs compatible docs folder

    Args:
        index: the main index
        dest: destination path of the documentation
        makeindex: generate an index file
        onlyinstalled: if True, only generate documentation for installed plugins/opcodes
        splitindex: if True, generate one index page per plugin

    """
    dest = dest.expanduser().absolute()
    if dest.exists():
        _debug(f"Removing existing doc folder: {str(dest)}")
        shutil.rmtree(dest.as_posix())
    css_folder = dest / "css"
    opcodes_folder = dest / "opcodes"
    opcodes_assets_folder = opcodes_folder / "assets"

    for folder in [dest, css_folder, opcodes_folder, opcodes_assets_folder]:
        folder.mkdir(exist_ok=True, parents=True)

    # copy the stylesheet, adding the no-underline overrides
    cssfile = css_folder / "syntax-highlighting.css"
    cssfile.write_text(_syntax_highlighting_css() + "\n" + _DOCS_CSS_OVERRIDES, encoding="utf-8")

    for plugin in index.plugins.values():
        if onlyinstalled and not index.is_plugin_installed(plugin):
            continue
        doc_folder = plugin.resolve_doc_folder()
        if doc_folder is None:
            _debug(f"No docs found for plugin: {plugin.name}")
            continue

        docs = doc_folder.glob("*.md")
        _debug(f"Copying docs to {opcodes_folder}")
        for doc in docs:
            _debug(" copying", str(doc))
            if splitindex and doc.stem in plugin.opcodes:
                text = doc.read_text(encoding="utf-8")
                text = _docs_add_plugin_link(text, plugin.name)
                (opcodes_folder / doc.name).write_text(text, encoding="utf-8")
            else:
                shutil.copy(doc.as_posix(), opcodes_folder.as_posix())

        # copy assets
        source_assets_folder = doc_folder / "assets"
        if source_assets_folder.exists() and source_assets_folder.is_dir():
            _debug(f"Copying assets for plugin {plugin.name}")
            _copy_recursive(source_assets_folder, opcodes_assets_folder)
        else:
            _debug(f"No assets to copy for plugin {plugin.name}")

    if makeindex:
        _docs_generate_index(index, dest / "index.md", splitindex=splitindex)


_MANPAGE_SYNTAX_TAG_RE = re.compile(r"^\s*#+\s+[s|S]yntax\s*$")
_MANPAGE_EXAMPLE_TAG_RE = re.compile(r"^\s*#+\s*[eE]xamples?\s*$")
_RETURN_VARS_RE = re.compile(
    r"(?:"
    r"(?:[a-zA-Z][a-zA-Z0-9_]*(?::[a-zA-Z])?(?:\[\s*\])*"   # a variable, e.g. `kres`, `dim:i`, `aout[]`
    r"|\[(?:[^\[\]]|\[[^\]]*\])*\])"                        # a bracket group of outputs, e.g. `[a1, ...]`
    r"\s*(?:,\s*)?"
    r")*\s*=?\s*"
)


def _is_syntax_line(line: str, opcode: str) -> bool:
    """
    Return True if the given line (taken from the `# Syntax` section of a
    manpage) describes the syntax of the given opcode.

    A syntax line must contain the opcode name (as a whole word) either at the
    beginning of the line or after a return-value list, which accepts both the
    classic syntax (`ires opcode iarg1, karg2`) and the more modern
    function-call style (`res:i = opcode(arg1, arg2)`) used by e.g. the semsys
    manpages. Lines that merely mention the opcode in prose are rejected.
    """
    s = line.strip()
    if not s:
        return False
    if s.startswith(("```", "#", "!", ";", ">", "|", "*", "-", "+", "<", "/", "`", "\\")):
        return False
    if s.startswith("MYFLT"):
        return False
    opc_re = r"(?<![A-Za-z0-9_])" + re.escape(opcode) + r"(?![A-Za-z0-9_])"
    # GEN function-table statements, e.g. `f1 0 4096 "lorenz" 0 30 1600 ...`
    if re.match(r"^f\d+\b", s):
        return re.search(opc_re, s) is not None
    m = re.search(opc_re, s)
    if m:
        # The text before the opcode must look like a (possibly empty) list of
        # return values, otherwise the line is prose mentioning the opcode
        prefix = s[:m.start()]
        if '"' in prefix or '`' in prefix:
            return False
        return not prefix or _RETURN_VARS_RE.fullmatch(prefix) is not None
    # The opcode name does not appear as-is: accept a line whose first token is
    # a variant of the opcode name obtained by appending characters to it
    # (e.g. `pyruni` in the manpage of `pyrun`). A line whose first token is
    # only a *prefix* of the opcode (e.g. `dict_del` in the manpage of
    # `dict_delk`) is treated as malformed by the caller.
    firsttok = re.match(r"[A-Za-z0-9_]+", s)
    if not firsttok:
        return False
    return firsttok.group(0).startswith(opcode)


def _is_syntax_content_line(line: str) -> bool:
    """
    Return True if the given line (from the `# Syntax` section of a manpage) is
    a non-empty content line, i.e. not a code fence, heading, comment,
    admonition or other markdown construct. Used to detect a syntax block which
    has content but whose opcode name is missing from it.
    """
    s = line.strip()
    if not s:
        return False
    if s.startswith(("```", "#", "!", ";", ">", "|", "*", "-", "+", "<", "/", "`", "\\")):
        return False
    return not s.startswith("MYFLT")


def _manpage_syntax(lines: list[str], opcode: str) -> tuple[list[str], str, bool]:
    """
    Parse the syntax block of a manpage

    Returns:
        a tuple (syntax lines, syntax error message, whether the "opcode" is
        a GEN routine)
    """
    syntaxlines: list[str] = []
    insyntax = False
    had_syntax_content = False
    for line in lines:
        if not insyntax:
            if _MANPAGE_SYNTAX_TAG_RE.search(line):
                insyntax = True
            continue
        if re.search(r"^\s*[#!;/]", line):
            break
        if _is_syntax_line(line, opcode):
            syntaxlines.append(line.strip().split(";", maxsplit=1)[0].strip())
        elif _is_syntax_content_line(line):
            had_syntax_content = True

    syntax_error = ''
    if insyntax and had_syntax_content:
        opc_re = r"(?<![A-Za-z0-9_])" + re.escape(opcode) + r"(?![A-Za-z0-9_])"
        if not any(re.search(opc_re, syntax) for syntax in syntaxlines):
            # the syntax block exists and has content, but the opcode name is
            # missing from it (e.g. `dict_del ...` in the manpage of dict_delk)
            syntax_error = f"Opcode {opcode} does not appear in the syntax line of its manpage"
            syntaxlines = []

    # A GEN function-table statement, e.g. `f1 0 4096 "lorenz" 0 30 ...`,
    # identifies the "opcode" as a GEN routine rather than an opcode
    is_gen = any(re.match(r"^f\d+\b", syntax) for syntax in syntaxlines)
    return syntaxlines, syntax_error, is_gen


def _manpage_abstract(lines: list[str], opcode: str, manpage: Path) -> str:
    """
    Extract the abstract of a manpage

    The abstract is the first non-empty line after the ``# Abstract`` tag. If
    the manpage has no such tag, it is the text between the title and the next
    tag.
    """
    if any("# Abstract" in line for line in lines):
        it = iter(lines)
        for line in it:
            if "# Abstract" in line:
                break
        for line in it:
            line = line.strip()
            if not line:
                continue
            return line if not line.startswith("#") else ""
        _debug(f"No abstract in manpage file {manpage}")
        return ''

    _debug(f"get_abstract: manpage for opcode {opcode} has no # Abstract tag")
    it = iter(lines)
    for line in it:
        line = line.strip()
        if line:
            if line.startswith("#") and line.split()[-1] == opcode:
                break
            raise ParseError(f"Expected title, got {line}")
    for line in it:
        line = line.strip()
        if line:
            return line if not line.startswith("#") else ""
    return ''


def _manpage_example(lines: list[str]) -> str:
    """
    Return the first non-empty line of the examples section of a manpage
    """
    inexample = False
    for line in lines:
        if not inexample:
            if _MANPAGE_EXAMPLE_TAG_RE.search(line):
                inexample = True
            continue
        if re.match(r"^\s*#+", line):
            break
        s = line.strip()
        if not s or s.startswith("```"):
            continue
        return s
    return ''


def _manpage_parse(manpage: Path, opcode: str) -> ManPage:
    lines = manpage.read_text(encoding="utf-8").splitlines()
    syntaxes, syntax_error, is_gen = _manpage_syntax(lines, opcode)
    abstract = _manpage_abstract(lines, opcode, manpage)
    example = _manpage_example(lines)
    if not example:
        _debug(f"No example in manpage file {manpage}")
    return ManPage(syntaxes=syntaxes, abstract=abstract, syntax_error=syntax_error,
                   is_gen=is_gen, example=example)


def _manpage_csd_example(manpage: Path) -> str | None:
    """
    Extract the first complete CSD example from a manpage

    A complete example is one enclosed in ``<CsoundSynthesizer>`` /
    ``</CsoundSynthesizer>`` tags. The first such example in the page is
    returned, with the tags included.

    Returns:
        the example as a string, or None if no complete CSD example was found
    """
    lines = manpage.read_text(encoding="utf-8").splitlines()
    start: int | None = None
    for i, line in enumerate(lines):
        s = line.strip()
        if start is None:
            if s == "<CsoundSynthesizer>":
                start = i
        elif s == "</CsoundSynthesizer>":
            # drop stray markdown code-fence markers (some manpages close the
            # fence before the closing tag)
            body = [line.rstrip() for line in lines[start:i + 1]
                    if not line.strip().startswith(("```", "~~~"))]
            return "\n".join(body) + "\n"
    return None


def _docs_plugin_content(plugin: Plugin) -> tuple[str, str, list[tuple[str, str]]]:
    """
    Return the descriptions of a plugin and the opcodes which have a manpage

    Returns:
        a tuple (short description, long description, [(opcode, abstract), ...]),
        where the opcodes are sorted by name
    """
    opcodes: list[tuple[str, str]] = []
    for opcode in sorted(plugin.opcodes):
        manpage = plugin.manpage(opcode)
        if not manpage:
            _debug(f"opcode {opcode} has no manpage")
            continue
        parsedmanpage = _manpage_parse(manpage, opcode)
        if not parsedmanpage or not parsedmanpage.abstract:
            _errormsg(f"Could not get abstract for opcode {opcode}")
            continue
        opcodes.append((opcode, parsedmanpage.abstract))
    short_description = plugin.short_description or f"Opcodes provided by the {plugin.name} plugin"
    return short_description, plugin.long_description, opcodes


_DOCS_INDEX_MAX_OPCODES = 20


def _docs_opcode_summary(opcodes: list[tuple[str, str]],
                         limit: int = _DOCS_INDEX_MAX_OPCODES) -> str:
    """
    Return a comma-separated list of opcode names, truncated after `limit`
    items with an ellipsis
    """
    names = [opcode for opcode, _ in opcodes]
    if len(names) > limit:
        return ", ".join(names[:limit]) + ", ..."
    return ", ".join(names)


def _docs_table_cell(text: str) -> str:
    """Escape the characters which would break a markdown table cell"""
    return text.replace("|", "\\|")


def _docs_generate_plugin_index(plugin: Plugin, long_description: str,
                                opcodes: list[tuple[str, str]], outfile: Path) -> None:
    """
    Generate the index page for a single plugin (`index-<plugin>.md`)
    """
    author = plugin.author
    if plugin.email:
        author = f"{author} ({plugin.email})" if author else plugin.email
    lines = [f"# {plugin.name}\n", f"Author: {author}\n"]
    if plugin.url:
        lines.append(f"URL: {plugin.url}\n")
    if long_description:
        lines.append(long_description + "\n")
    if opcodes:
        lines.append("| Opcode | Description |")
        lines.append("| ------ | ----------- |")
        lines.extend(f"| [{opcode}](opcodes/{opcode}.md) | {_docs_table_cell(abstract)} |"
                     for opcode, abstract in opcodes)
    with open(outfile, "w", encoding="utf-8") as f:
        f.write("\n".join(lines))


def _docs_generate_index(index: MainIndex, outfile: Path, splitindex=False) -> None:
    """
    Generate an index for the documentation

    If `splitindex` is True, a per-plugin index page (`index-<plugin>.md`) is
    written next to `outfile`. In that case the general index starts with a
    list of links to the plugin sections, and each plugin section has a heading
    linking to the plugin's own index page, followed by the plugin's author, its
    long description and a truncated comma-separated list of its opcodes.

    Arguments:
        index: the main index
        outfile: the path to write the index to (normally an index.md file)
        splitindex: if True, generate one index page per plugin
    """
    lines: list[str] = []
    _ = lines.append
    _("# Plugins\n")
    plugins = sorted(index.plugins.values(), key=lambda plugin: plugin.name)
    contents = [(plugin, *_docs_plugin_content(plugin)) for plugin in plugins]
    if splitindex:
        for plugin, short_description, _long_description, _opcodes in contents:
            _(f"* [{plugin.name}](#{plugin.name}): {short_description}")
        _("")
    for i, (plugin, short_description, long_description, opcodes) in enumerate(contents):
        if splitindex:
            if i > 0:
                _("---\n")
            _(f"## [{plugin.name}](index-{plugin.name}.md)\n")
            _(f"Author: {plugin.author}\n")
            if long_description:
                _(long_description + "\n")
            if opcodes:
                _(_docs_opcode_summary(opcodes) + "\n")
            pluginindex = outfile.parent / f"index-{plugin.name}.md"
            _debug(f"Writing plugin index to {pluginindex}")
            _docs_generate_plugin_index(plugin, long_description, opcodes, pluginindex)
        else:
            _(f"## {plugin.name}\n")
            _(short_description + '\n')
            lines.extend(f"  * [{opcode}](opcodes/{opcode}.md): {abstract}"
                         for opcode, abstract in opcodes)

        _("")
    with open(outfile, "w", encoding="utf-8") as f:
        f.write("\n".join(lines))


###############################################################
#                        Subcommands                          #
###############################################################


def cmd_list(mainindex: MainIndex, args) -> str:
    """
    Lists plugins available for download

    By default only plugins with a binary available for the current
    platform/csound version are listed. Use the --all flag to list all
    plugins, even those without a matching binary.
    """
    if args.json:
        d = mainindex.list_plugins_as_dict(installed=args.installed, all=args.all)
        if args.outfile:
            with open(args.outfile, "w", encoding="utf-8") as f:
                json.dump(d, f, indent=2)
        else:
            print(json.dumps(d, indent=2))
        return ''
    else:
        if args.outfile:
            _debug("list: --outfile/-o is only valid together with --json, ignoring it")
        header = True
        if args.oneline or args.nameonly or args.noheader:
            header = False
        ok = (mainindex.list_plugins(installed=args.installed, nameonly=args.nameonly, oneline=args.oneline,
                                     upgradeable=args.upgradeable, header=header, available=not args.all))
        return '' if ok else 'Error while listing plugins'


def cmd_show(index: MainIndex, args) -> str:
    """
    Returns True on success
    """
    ok = index.show_plugin(args.plugin, binary_url=args.full)
    return '' if ok else "Errors while showing plugins"


def cmd_rm(index: MainIndex, args) -> str:
    """
    Remove a plugin
    """
    errors = 0
    for pluginname in args.plugin:
        plugdef = index.plugins.get(pluginname)
        if not plugdef:
            _errormsg(f"Plugin {pluginname} not defined. Known plugins: {', '.join(index.plugins.keys())}")
            errors += 1
            continue
        try:
            index.uninstall_plugin(plugdef)
        except Exception as e:
            _errormsg(str(e))
            errors += 1
    return '' if not errors else 'Errors while removing plugins'


def cmd_install(index: MainIndex, args) -> str:
    """
    Install or upgrade a plugin

    If the plugin is installed but with a prior version, it will
    be upgraded. If it is installed but with an unknown version,
    installation is only performed if the --force flag is given

    Returns True if success

    Flags:
        --force  - force installation even if plugin is already installed

    Args:
        plugin   - name of the plugin to install
    """
    allplugins: list[Plugin] = []
    for pattern in args.plugins:
        matched = [plugin for name, plugin in index.plugins.items()
                   if fnmatch.fnmatch(name, pattern)]
        if matched:
            allplugins.extend(matched)
    if not allplugins:
        return "No plugins matched"

    allplugins = list(set(allplugins))  # remove duplicates
    errors = []
    for plugin in allplugins:
        plugininfo = index.installed_plugin_info(plugin)
        if not plugininfo:
            # Not installed
            _debug(f"Plugin {plugin.name} not installed, installing")
        elif not plugininfo.versionstr or plugininfo.versionstr == UNKNOWN_VERSION:
            # plugin is installed but without a corresponding install manifest.
            if not args.force:
                errors.append(f"Plugin {plugin.name} is already installed. Use --force to force reinstall")
        else:
            if plugin.versiontuple <= plugininfo.versiontuple:
                _debug(f"Plugin {plugin.name}, version: {plugin.version}")
                _debug(f"    Installed version: {plugininfo.versionstr}")
                _info(f"Installed version of plugin {plugin.name} is up-to-date")
                continue
            _info(f"Updating plugin {plugin.name}: "
                  f"{plugininfo.versionstr} -> {plugin.version}")
        error = index.install_plugin(plugin)
        if error:
            _debug(f"Errors while installing {plugin.name}")
            errors.append(error)
    return '' if not errors else '; '.join(errors)


def _open_in_default_application(path: str):
    """
    Open path with the app defined to handle it by the user
    at the os level (xdg-open in linux, start in win, open in osx)
    """
    platform = sys.platform
    if platform == 'linux':
        subprocess.call(["xdg-open", path])
    elif platform == "win32":
        os.startfile(path)  # type: ignore
    elif platform == "darwin":
        subprocess.call(["open", path])
    else:
        raise RuntimeError(f"platform {platform} not supported")


def cmd_man(idx: MainIndex, args) -> str:
    """
    Show man page for an installed opcode

    Returns True if success

    Flags:
        --html      - Use .html file instead of .md version
        --path      - Do not open manpage, only print the path
        --external  - Open file in external app. This is only used when opening the markdown page. Without this
                      the markdown is output to the terminal
        --example   - Show the first complete CSD example of the manpage instead of the manpage itself.
                      With --simplepath, the example is saved to a temporary .csd file and its path printed
        opcode      - opcode(s) to get manpage of. Can be a wildcard
    """
    if args.example and args.path:
        return "man: --example cannot be combined with --path"
    opcodes: list[Opcode] = []
    fmt = "html" if args.html else "markdown"
    for pattern in args.opcode:
        opcodes.extend(opcode for opcode in idx.defined_opcodes()
                       if fnmatch.fnmatch(opcode.name, pattern))
    if not opcodes:
        if args.example:
            return "man: --example needs an opcode"
        # open the index
        htmlidx = RISSET_GENERATED_DOCS / "site" / "index.html"
        if not htmlidx.exists():
            return f"Index file for the documentation not found (path: {htmlidx.as_posix()}"
        _open_in_default_application(htmlidx.as_posix())
    else:
        for opcode in opcodes:
            _debug("man: processing opcode ", opcode.name)
            path = idx.find_manpage(opcode=opcode.name, markdown=fmt == "markdown")
            if not path:
                _errormsg(f"No manpage for opcode {opcode.name}")
                continue
            if args.example:
                example = _manpage_csd_example(path)
                if example is None:
                    _errormsg(f"No complete CSD example found in the manpage for opcode {opcode.name}")
                    continue
                if args.simplepath:
                    fd, csdpath = tempfile.mkstemp(prefix=f"risset-{opcode.name}-", suffix=".csd")
                    with os.fdopen(fd, "w", encoding="utf-8") as f:
                        f.write(example)
                    print(csdpath)
                else:
                    _print_csd_example(example, style=args.theme)
            elif args.path:
                # just print the path
                print(f"{opcode.name}:{str(path)}")
            elif args.simplepath:
                print(str(path))
            elif fmt == "markdown":
                if args.external:
                    _open_in_default_application(path.as_posix())
                else:
                    _show_markdown_file(path, style=args.theme)
            else:
                # open it in the default application
                _open_in_default_application(str(path))
    return ''


def cmd_resetcache(args) -> str:
    if args.full:
        _debug(f"Removing risset data repo: {RISSET_DATAREPO_LOCALPATH}")
        _rm_dir(RISSET_DATAREPO_LOCALPATH)
        _debug(f"Removing git clones from {RISSET_CLONES_PATH}")
        _rm_dir(RISSET_CLONES_PATH)
    if _MANPAGES_CACHE_DIR.exists():
        _debug(f"Removing manpage cache: {_MANPAGES_CACHE_DIR}")
        _rm_dir(_MANPAGES_CACHE_DIR)
    else:
        _debug("No cache found")
    # remove the legacy whole-index pickle, if any (from older risset versions)
    legacy_pickle = RISSET_ROOT / "mainindex.pickle"
    if legacy_pickle.exists():
        _debug(f"Removing legacy main index pickle: {legacy_pickle}")
        os.remove(legacy_pickle)
    return ''


def cmd_csound_install(args) -> str:
    """
    Install Csound via getcsound's bootstrapping installer

    ``getcsound`` runs the official Csound 7 installers bundled with the
    package. By default the latest official release is installed; with
    ``--nightly`` the latest nightly/develop build is installed instead (on
    macOS and Windows; ignored on Linux). If Csound is already installed the
    installation is skipped, unless ``--force`` is given.

    On Windows the installer needs Administrator rights (it installs
    machine-wide), so it should be run from an elevated session.
    """
    import getcsound

    alreadyinstalled = False
    if not args.force:
        try:
            _csoundlib_version()
            alreadyinstalled = True
        except (OSError, ImportError):
            pass

    if alreadyinstalled:
        _info("csound is already installed")
        _info("Use 'risset csound install --force' to reinstall it")
        return ''

    _info("Installing csound...")
    try:
        installation = getcsound.install_csound(quiet=False, release=not args.nightly)
    except getcsound.GetCsoundError as e:
        return f"Could not install csound: {e}"

    try:
        major, minor = _csoundlib_version()
    except (OSError, ImportError):
        _info(f"Csound installed successfully at {installation.libpath}")
    else:
        _info(f"Csound {major}.{minor} installed successfully")
    return ''


def cmd_list_installed_opcodes(plugins_index: MainIndex, args) -> str:
    """
    Print a list of installed opcodes

    Since we don't probe if a plugin is recognized by csound, we only
    list opcodes present in installed plugins, without checking if
    csound actually lists them as installed

    A user can always

    """
    for opcode in plugins_index.defined_opcodes():
        if args.all or opcode.installed:
            if args.long:
                print(f"{opcode.name.ljust(20)}{opcode.plugin.ljust(12)}{_abbrev(opcode.abstract, 60)}")
            else:
                print(opcode.name)
    return ''


_COMPLETION_FILENAMES = {
    "fish": "risset.fish",
    "bash": "risset.bash",
    "zsh": "_risset",
}


def _completion_source(shell: str) -> str:
    """Return the contents of the completion file for the given shell"""
    import importlib.resources
    filename = _COMPLETION_FILENAMES[shell]
    resource = importlib.resources.files("risset") / "data" / "completions" / filename
    return resource.read_text(encoding="utf-8")


def _detect_current_shell() -> str | None:
    """
    Best-effort detection of the shell risset was invoked from.

    The parent process name is inspected first, falling back to the SHELL
    environment variable. Returns one of 'fish', 'bash' or 'zsh', or None
    if the shell could not be determined.
    """
    candidates: list[str] = []
    try:
        out = subprocess.check_output(["ps", "-o", "comm=", "-p", str(os.getppid())],
                                      text=True, stderr=subprocess.DEVNULL).strip()
        if out:
            candidates.append(out)
    except (OSError, subprocess.SubprocessError):
        pass
    shell = os.environ.get("SHELL")
    if shell:
        candidates.append(shell)
    for candidate in candidates:
        name = Path(candidate).name.lstrip("-")
        if name in _COMPLETION_FILENAMES:
            return name
    return None


def _completion_install_dir(shell: str) -> Path:
    """
    Return the user completion directory for the given shell

    Follows the XDG base directory specification, with the usual defaults:
        fish  ~/.config/fish/completions
        bash  ~/.local/share/bash-completion/completions
        zsh   ~/.local/share/zsh/site-functions
    """
    config_home = os.environ.get("XDG_CONFIG_HOME")
    data_home = os.environ.get("XDG_DATA_HOME")
    config_root = Path(config_home) if config_home else Path.home() / ".config"
    data_root = Path(data_home) if data_home else Path.home() / ".local" / "share"
    if shell == "fish":
        return config_root / "fish" / "completions"
    elif shell == "bash":
        return data_root / "bash-completion" / "completions"
    elif shell == "zsh":
        return data_root / "zsh" / "site-functions"
    raise ValueError(f"Unknown shell: {shell}")


def _install_completion(shell: str) -> Path:
    """Install the completion file for the given shell, returning its path"""
    destdir = _completion_install_dir(shell)
    destdir.mkdir(parents=True, exist_ok=True)
    destfile = destdir / _COMPLETION_FILENAMES[shell]
    # A completion file may itself be a symlink (for example, into a dotfiles
    # checkout). Ensure the resolved target's parent exists too; creating
    # destdir alone does not help when that symlink points into a missing dir.
    target = destfile.resolve()
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(_completion_source(shell), encoding="utf-8")
    return destfile


def cmd_dev_completions(args) -> str:
    """
    Output (or install) the shell completion for a given shell

    The shell can be selected explicitly (--fish, --bash, --zsh); otherwise
    it is detected from the calling process. With --install the completion
    is written to the user completion directory of that shell instead of
    being printed to stdout.
    """
    if _session.platform not in ("linux", "macos"):
        return f"Shell completions are only supported on linux and macos, not on '{_session.platform}'"

    shell = args.shell or _detect_current_shell()
    if shell is None:
        return ("Could not detect the current shell. Use --fish, --bash or --zsh "
                "to select one explicitly")

    if args.install:
        destfile = _install_completion(shell)
        _info(f"Installed {shell} completions to {destfile}")
        if shell == "zsh":
            _info("Make sure the directory is in your $fpath before calling compinit")
        return ''

    print(_completion_source(shell), end='')
    return ''


def cmd_dev_opcodemap(idx: MainIndex, args) -> str:
    """
    Output a json map of all plugins, their latest version and their opcodes

    The output has the structure::

        {"plugins": {"<pluginname>": {"version": "<version>", "opcodes": [...]}}}
    """
    plugins = {
        plugin.name: {
            'version': plugin.version,
            'opcodes': plugin.opcodes,
        }
        for plugin in idx.plugins.values()
    }
    jsonstr = json.dumps({'plugins': plugins}, indent=2)
    if args.outfile:
        Path(args.outfile).write_text(jsonstr, encoding="utf-8")
    else:
        print(jsonstr)
    return ''


def cmd_dev_opcodesxml(idx: MainIndex, args) -> str:
    outstr = idx.generate_opcodes_xml()
    outfile = args.outfile or RISSET_OPCODESXML
    if outfile == 'stdout':
        print(outstr)
    else:
        Path(outfile).write_text(outstr, encoding="utf-8")
        _debug(f"Generated opcodes.xml at '{outfile}'")
    return ''


def cmd_dev_codesign(idx: MainIndex, args) -> str:
    if _session.platform != 'macos':
        return f"Code signing is only available for macos, not for '{_session.platform}'"

    plugins = idx.available_plugins(installed_only=True)
    dylibs = []
    for plugin in plugins:
        info = idx.installed_plugin_info(plugin)
        assert info is not None
        dylibs.append(info.dllpath.as_posix())

    if not dylibs:
        _debug(f"Did not find any binary to sign. Plugins: {plugins}")
    else:
        _debug(f"Code signing the following plugin binaries: {dylibs}")
        macos_codesign(dylibs)

    return ''


def cmd_makedocs(idx: MainIndex, args) -> str:
    """
    Generate the documentation for all opcodes

    Options:
        --onlyinstalled: if True, only generate documentation for installed opcodes
        --split-index: if True, generate one index page per plugin and make the general index
            link to it
        --minimal: if True, use a minimal mkdocs configuration (default mkdocs theme, minimal
            navigation) to reduce build time
        --sidebar: sidebar style for the html documentation: "narrow" (default),
            "hidden", or "normal" (use the theme default)
        --outfolder: if given the documentation is placed in this folder. Otherwise, it is
            placed in RISSET_GENERATED_DOCS
    """
    outfolder = args.outfolder or RISSET_GENERATED_DOCS

    t = time.perf_counter()
    try:
        _generate_documentation(idx, dest=Path(outfolder), buildhtml=True, onlyinstalled=args.onlyinstalled,
                                opcodesxml=RISSET_OPCODESXML, splitindex=args.split_index,
                                minimal=args.minimal, sidebar=args.sidebar)
    except Exception as e:
        return str(e)
    _debug(f"makedocs total took {time.perf_counter() - t:.2f}s")

    _info(f"Documentation generated in {outfolder}")
    _info(f"Saved opcodes.xml to {RISSET_OPCODESXML}")
    return ''


def cmd_info(idx: MainIndex, args) -> str:
    import importlib.metadata
    import time
    lastupdate = int((time.time() - idx.indexfile.stat().st_mtime) / 86400)

    d = {
        'version': importlib.metadata.version("risset"),
        'index-version': idx.version,
        'pluginspath': idx.user_plugins_path.as_posix(),
        'rissetroot': RISSET_ROOT.as_posix(),
        'clonespath': RISSET_CLONES_PATH.as_posix(),
        'assetspath': RISSET_ASSETS_PATH.as_posix(),
        'htmldocs': (RISSET_GENERATED_DOCS/"site").as_posix(),
        'manpages': (RISSET_GENERATED_DOCS/"docs/opcodes").as_posix(),
        'datarepo': RISSET_DATAREPO_LOCALPATH.as_posix(),
        'opcodesxml': (RISSET_ROOT / "opcodes.xml").as_posix(),
        'days-since-update': lastupdate,
        'indexfile': idx.indexfile.as_posix(),
        'manpage-cache': _MANPAGES_CACHE_DIR.as_posix() if _MANPAGES_CACHE_DIR.exists() else '',
        'csound-version': ".".join(str(part) for part in _session.csound_version_tuple),
        'csound-installed': idx.csound_installed,
        'installed-plugins': [plugin.name for plugin in idx.plugins.values()
                              if idx.is_plugin_installed(plugin)]
    }
    if args.full:
        d['plugins'] = idx.list_plugins_as_dict()
    jsonstr = json.dumps(d, indent=True)
    if args.outfile:
        Path(args.outfile).write_text(jsonstr, encoding="utf-8")
    else:
        print(jsonstr)
    return ''


def cmd_upgrade(idx: MainIndex, args) -> str:
    """ Upgrades all installed packages if they can be upgraded """
    errors: list[str] = []
    for plugin in idx.plugins.values():
        if not idx.is_plugin_installed(plugin):
            continue
        info = idx.installed_plugin_info(plugin)
        if not info or info.versiontuple == (0, 0, 0):
            _debug(f"Upgrade: plugin {plugin.name} installed manually, will not upgrade")
        elif plugin.versiontuple <= info.versiontuple:
            _debug(f"Upgrade: plugin {plugin.name} already up to date"
                   f" (installed version: {info.versiontuple}, latest version: {plugin.versiontuple}")
        else:
            _debug(f"Upgrading plugin {plugin.name} from {info.versiontuple} to {plugin.versiontuple}")
            err = idx.install_plugin(plugin)
            if err:
                _errormsg(f"Error while installing {plugin.name}")
                _errormsg("    " + str(err))
                errors.append(f"{plugin.name}: {err}")
    return '' if not errors else '; '.join(errors)


def cmd_download(idx: MainIndex, args) -> str:
    """Downloads a binary for a given plugin"""
    outfolder = args.path
    if not outfolder:
        outfolder = Path.cwd().as_posix()

    if not os.path.exists(outfolder):
        return f"download: Output folder '{outfolder}' does not exist"

    platformid = args.platform
    if not platformid:
        platformid = _session.platformid
    else:
        platformid = _normalize_platform(platformid)

    plugin = idx.plugins.get(args.plugin)
    if plugin is None:
        pluginnames = ', '.join(idx.plugins.keys())
        return f"download: Unknown plugin '{args.plugin}'. Available plugins: {pluginnames}"


    dllpath = idx.get_plugin_dll(plugin=plugin, platformid=platformid)
    if not dllpath.exists():
        return (f"Error while downloading binary for plugin '{plugin.name}'. "
                f"Expected to find the binary at '{dllpath}', but the path does not exist")

    outfile = Path(outfolder) / dllpath.name
    if outfile.exists():
        return f"download: the destination path '{outfile}' already exists."

    shutil.move(dllpath, outfolder)
    _info(f"Downloaded binary for plugin '{plugin.name}' to '{outfile}'")
    return ''


def _validate_manpages(root: dict, infile: str) -> str:
    """
    Validate the manpage of every opcode defined in the manifest

    For each opcode it is checked that:
        * the manpage file exists
        * the manpage has a valid syntax definition (a syntax block
          containing the opcode name)
        * the manpage has an abstract
        * the manpage has an example

    Args:
        root: the loaded manifest as a dict
        infile: the path to the manifest file. It is used to resolve the doc
            folder relative to the manifest and to build the error messages

    Returns:
        an empty str if ok, a list of errors (separated by ';') otherwise
    """
    try:
        plugin = Plugin(
            name=root['name'],
            url='',
            version=root.get('version', ''),
            short_description=root.get('short_description', ''),
            binaries=[],
            opcodes=root.get('opcodes', []),
            author=root.get('author', ''),
            email=root.get('email', ''),
            cloned_path=Path(infile).resolve().parent,
            long_description=root.get('long_description', ''),
            doc_folder=root.get('doc', 'doc'),
        )
    except Exception as e:
        return f"Error in {infile}: Could not build plugin definition to validate manpages: {e}"

    try:
        plugin.resolve_doc_folder()
    except OSError as e:
        return f"Error in {infile}: {e}"

    errors = []
    for opcode in plugin.opcodes:
        manpage = plugin.manpage(opcode)
        if manpage is None:
            errors.append(f"Opcode '{opcode}' has no manpage")
            continue
        try:
            parsed = _manpage_parse(manpage, opcode)
        except Exception as e:
            errors.append(f"Opcode '{opcode}': error parsing manpage: {e}")
            continue
        if parsed is None:
            errors.append(f"Opcode '{opcode}': manpage could not be parsed")
            continue
        if parsed.is_gen:
            # a GEN function-table statement is not an opcode
            continue
        if not parsed.syntaxes:
            errors.append(f"Opcode '{opcode}': "
                          f"{parsed.syntax_error or 'manpage has no valid syntax definition'}")
        if not parsed.abstract:
            errors.append(f"Opcode '{opcode}': manpage has no abstract")
        if not parsed.example:
            errors.append(f"Opcode '{opcode}': manpage has no example")
    allerrors = [f"Error in {infile}: {error}" for error in errors]
    return '; '.join(allerrors) if allerrors else ''


def _check_manifest_key(d: dict, key: str, valuetype: type | tuple[type, ...] = str,
                        validator: Callable[[Any], str | None] | None = None) -> str:
    """
    Check that a manifest dict has a key of the expected type

    Returns:
        an empty string if the key is valid, an error message otherwise
    """
    if key not in d:
        return f"Key '{key}' not found"
    value = d[key]
    if not isinstance(value, valuetype):
        return f"Expected a value of type {valuetype}, got {value}"
    if validator:
        errormsg = validator(value)
        if errormsg:
            return errormsg
    return ''


def _validate_version(version: str) -> str | None:
    parts = version.split(".")
    if not 1 <= len(parts) <= 3:
        return f"Invalid version: {version}"
    if not all(part.isdecimal() for part in parts):
        return f"Version parts must be integers, got {version}"
    return None


def _validate_platform(platform: str) -> str | None:
    if _normalize_platform(platform) not in _supported_platforms:
        return f"Invalid platform '{platform}', expected one of {_supported_platforms}"
    return None


def _validate_opcodes(opcodes: list) -> str | None:
    if not all(isinstance(opcode, str) for opcode in opcodes):
        return 'Invalid opcode list'
    return None


def _validate_binary(binary) -> str | None:
    if not isinstance(binary, dict):
        return f"Invalid binary definition, expected a dict, got a {binary}"
    if errormsg := _check_manifest_key(binary, "platform", validator=_validate_platform):
        return f"Invalid binary definition: {errormsg}"
    if errormsg := _check_manifest_key(binary, 'url'):
        return f"Invalid binary definition: {errormsg}"
    url = binary['url']
    assert isinstance(url, str)
    if url.endswith('.zip') and _check_manifest_key(binary, 'extractpath'):
        return f"The binary url is a zip file, an `extractpath` key is needed ({url=})"
    if errormsg := _check_manifest_key(binary, "csound_version"):
        return f"Invalid binary definition: {errormsg}"
    versionrangestr = binary['csound_version']
    try:
        versionrange = _parse_version(versionrangestr)
    except ParseError as e:
        return f"Invalid version in 'csound_version': {versionrangestr}, error: {e}"
    if not versionrange.supports_csound7():
        return (f"Invalid version in 'csound_version': {versionrangestr}. "
                f"Csound 6 is no longer supported")
    return None


def _validate_binaries(binaries: list) -> str | None:
    for binary in binaries:
        if errormsg := _validate_binary(binary):
            return errormsg
    return None


def validate_definition(infile: str) -> str:
    """
    Validate a risset.json definition

    It checks the structure of the manifest itself, as well as the manpage of
    each opcode defined in it. See `_validate_manpages`.

    Args:
        infile: the file to validate

    Returns:
        an empty str if ok, a list of errors (separated by ';') otherwise
    """
    if not os.path.exists(infile):
        return f"validate: file {infile} not found"
    try:
        root = json.loads(Path(infile).read_text(encoding="utf-8"))
    except json.JSONDecodeError as e:
        return f"validate: Error decoding json file '{infile}': {e}"

    errors = [
        _check_manifest_key(root, "name"),
        _check_manifest_key(root, "version", validator=_validate_version),
        _check_manifest_key(root, "opcodes", list, validator=_validate_opcodes),
    ]
    for key in ('short_description', 'author', 'email', 'license', 'repository'):
        errors.append(_check_manifest_key(root, key))
    errors.append(_check_manifest_key(root, "binaries", list, validator=_validate_binaries))

    allerrors = [f"Error in {infile}: {error}" for error in errors if error]
    if allerrors:
        return '; '.join(allerrors)
    return _validate_manpages(root, infile)


def cmd_validate(idx: MainIndex, args) -> str:
    """Validate a definition file"""
    return validate_definition(args.infile)


def _running_from_terminal() -> bool:
    return sys.stdin.isatty()


def _pygments_style(style: str) -> str:
    """ Map a user-facing theme name to a pygments style name """
    if style == 'dark':
        return 'fruity'
    if style == 'light':
        return 'friendly'
    from pygments.styles import STYLE_MAP
    return style if style in STYLE_MAP else 'default'


def _show_markdown_file(path: Path, style='dark') -> None:
    if not _running_from_terminal():
        _open_in_default_application(str(path))
        return

    from pygments import highlight
    from pygments.formatters import TerminalTrueColorFormatter
    from pygments.lexers import MarkdownLexer
    code = Path(path).read_text(encoding="utf-8")
    print(highlight(code, MarkdownLexer(), TerminalTrueColorFormatter(style=_pygments_style(style))))


def _print_csd_example(code: str, style='dark') -> None:
    """
    Print a CSD example to stdout, with syntax highlighting if stdout is a
    terminal and colors are enabled
    """
    if not sys.stdout.isatty() or 'NO_COLOR' in os.environ or _session.no_color:
        print(code)
        return

    from pygments import highlight
    from pygments.formatters import TerminalTrueColorFormatter
    from pygments.lexers import get_lexer_by_name
    print(highlight(code, get_lexer_by_name("csound"),
                    TerminalTrueColorFormatter(style=_pygments_style(style))))


def main():
    # Preliminary checks
    if sys.platform not in ("linux", "darwin", "win32"):
        _errormsg(f"Platform not supported: {sys.platform}")
        sys.exit(1)

    try:
        _get_git_binary()
    except RuntimeError:
        _errormsg("git command not found. Check that git is installed and in the PATH")
        sys.exit(1)

    def flag(parser, flag, help=""):
        parser.add_argument(flag, action="store_true", help=help)

    # Main parser
    parser = argparse.ArgumentParser(
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=textwrap.dedent("""\
            relevant environment variables:
              LIBCSOUNDPATH         Path to the Csound shared library
              LIBCSOUND_VERSION     Csound version (major.minor), used instead of querying it
              CS_USER_PLUGINDIR     Override the directory where user plugins are installed
              OPCODE7DIR64          Path to csound's system opcodes"""))
    flag(parser, "--debug", help="Print debug information")
    parser.add_argument("--no-color", dest="no_color", action="store_true",
                        help="Disable colored output")
    flag(parser, "--update", help="Update the plugins data before any action")
    flag(parser, "--stop-on-error", help="Stop parsing if an error is detected")
    parser.add_argument("--user-plugins-path", default="", help="Override the user plugins path, same as setting CS_USER_PLUGINDIR")
    flag(parser, "--version", help="Print version and exit")

    subparsers = parser.add_subparsers(dest='command')

    # List command
    list_cmd = subparsers.add_parser('list', help="List packages")

    flag(list_cmd, "--json", help="Outputs list as json")
    flag(list_cmd, "--all", help="List all plugins, even those without a binary "
                                 "for the current platform/csound version")
    flag(list_cmd, "--nameonly", help="Output just the name of each plugin")
    flag(list_cmd, "--installed", help="List only installed plugins")
    flag(list_cmd, "--upgradeable", help="List only installed packages which can be upgraded")
    flag(list_cmd, "--noheader", help="Do not print any extra information")
    list_cmd.add_argument("-o", "--outfile", help="Outputs to a file")
    list_cmd.add_argument("-1", "--oneline", action="store_true", help="List each plugin in one line")
    list_cmd.set_defaults(func=cmd_list)

    # Install command
    install_cmd = subparsers.add_parser("install", help="Install or update a package")
    flag(install_cmd, "--force", help="Force install/reinstall")
    install_cmd.add_argument("plugins", nargs="+",
                             help="Name of the plugin/plugins to install. "
                                  "Glob pattern are supported (enclose them inside quotation marks)")
    install_cmd.set_defaults(func=cmd_install)

    # remove command
    rm_cmd = subparsers.add_parser("remove", help="Remove a package")
    rm_cmd.add_argument("plugin", nargs="+", help="Plugin/s to remove")
    rm_cmd.set_defaults(func=cmd_rm)

    # show command
    show_cmd = subparsers.add_parser("show", help="Show information about a plugin")
    flag(show_cmd, "--full", help="Show additional information about a plugin")
    show_cmd.add_argument("plugin", help="Plugin to gather information about")
    show_cmd.set_defaults(func=cmd_show)

    # build docs
    makedocs_cmd = subparsers.add_parser("makedocs", help="Build the documentation for all defined plugins. "
                                                          "This depends on mkdocs being installed")
    makedocs_cmd.add_argument("--onlyinstalled", action="store_true", help="Build docs only for installed plugins")
    makedocs_cmd.add_argument("--split-index", dest="split_index", action="store_true",
                              help="Generate one index page per plugin (index-<plugin>.md) and link to it "
                                   "from the general index")
    makedocs_cmd.add_argument("--minimal", action="store_true",
                              help="Build the html docs with a minimal mkdocs configuration (default mkdocs "
                                   "theme and only the index in the navigation) to reduce build time")
    makedocs_cmd.add_argument("--sidebar", choices=_SIDEBAR_CHOICES, default="narrow",
                              help="Sidebar style for the html documentation: 'narrow' (default), "
                                   "'hidden' to hide it, or 'normal' to use the theme default")
    makedocs_cmd.add_argument("-o", "--outfolder", help="Destination folder to place the documentation",
                              default='')
    makedocs_cmd.set_defaults(func=cmd_makedocs)

    # man command
    man_cmd = subparsers.add_parser("man", help="Open manual page for an installed opcode. "
                                                "Multiple opcodes or a glob wildcard are allowed")
    pathgroup = man_cmd.add_mutually_exclusive_group()
    pathgroup.add_argument("-p", "--path", action="store_true",
                           help="Only print the path of the manual page. The format is <opcode>:<path>, allowing to "
                                "query the path for multiple opcodes")
    pathgroup.add_argument("-s", "--simplepath", action="store_true",
                           help="Print just the path of the manual page")
    fmtgroup = man_cmd.add_mutually_exclusive_group()
    fmtgroup.add_argument("-m", "--markdown", action="store_true",
                          help="Use the .md page instead of the .html version")
    fmtgroup.add_argument("--html", action="store_true",
                          help="Opens the .html version of the manpage in the default browser (or outputs the path"
                               " with the --path option)")
    fmtgroup.add_argument("--example", action="store_true",
                          help="Show the first complete CSD example of the manpage instead of the manpage itself. "
                               "With --simplepath the example is saved to a temporary .csd file and its path "
                               "is printed")
    man_cmd.add_argument("-e", "--external", action="store_true",
                         help="Open the man page in the default app. This is only"
                              " used when opening the markdown man page.")
    man_cmd.add_argument("--theme", default="dark",
                         choices=['dark', 'light', 'gruvbox-dark', 'gruvbox-light', 'material', 'fruity', 'native'],
                         help="Style used when displaying markdown files (default=dark)")
    man_cmd.add_argument("opcode", nargs="*",
                         help="Show the manual page of this opcode/opcodes. Multiple opcodes "
                              "can be given and each entry can be also a glob pattern (make sure to "
                              "enclose it in quotation marks)")
    man_cmd.set_defaults(func=cmd_man)

    # update command
    update_cmd = subparsers.add_parser("update", help="Update repository. Updates the metadata about available"
                                                      "packages, their versions, etc.")

    # list-opcodes
    listopcodes_cmd = subparsers.add_parser("listopcodes", help="List installed opcodes")
    listopcodes_cmd.add_argument("--all", action="store_true", help="List all opcodes, even those within not installed plugins")
    listopcodes_cmd.add_argument("-l", "--long", action="store_true", help="Long format")
    listopcodes_cmd.set_defaults(func=cmd_list_installed_opcodes)

    # reset
    reset_cmd = subparsers.add_parser("resetcache", help="Remove local cache")
    reset_cmd.add_argument("--full", action="store_true", help="Remove the entire cache. Otherwise only the index is reset")

    # info
    info_cmd = subparsers.add_parser("info", help="Outputs information about risset itself in json format")
    info_cmd.add_argument("--outfile", default=None, help="Save output to this path")
    info_cmd.add_argument("--full", action="store_true", help="Include all available information")
    info_cmd.set_defaults(func=cmd_info)

    # upgrade
    upgrade_cmd = subparsers.add_parser("upgrade", help="Upgrade any installed plugin to a new version, if there"
                                                        "is one")
    upgrade_cmd.set_defaults(func=cmd_upgrade)

    # download
    download_cmd = subparsers.add_parser('download', help='Download a plugin')
    download_cmd.add_argument('--path', help='Directory to download the plugin to (default: current directory)')
    download_cmd.add_argument('--platform', help='The platform of the plugin to download (default: current platform)',
                              choices=['linux', 'macos', 'windows', 'macos-arm64', 'linux-arm64'])
    download_cmd.add_argument('plugin', help='The name of the plugin to download')
    download_cmd.set_defaults(func=cmd_download)

    # validate
    validate_cmd = subparsers.add_parser("validate", help="Validate a risset.json definition and the "
                                                          "manpage of each defined opcode")
    validate_cmd.add_argument('infile', help="File to validate. By default, a risset.json definition")
    validate_cmd.set_defaults(func=cmd_validate)

    # dev: risset dev opcodesxml
    #      risset dev opcodemap
    #      risset dev codesign
    dev_cmd = subparsers.add_parser("dev", help="Commands for developer use")
    dev_subparsers = dev_cmd.add_subparsers(dest='dev_command')

    dev_opcodemap_cmd = dev_subparsers.add_parser(
        "opcodemap", help="Output a json map of all plugins, their latest version and their opcodes")
    dev_opcodemap_cmd.add_argument("--outfile", default=None, help="Save output to this path")
    dev_opcodemap_cmd.set_defaults(func=cmd_dev_opcodemap)

    dev_opcodesxml_cmd = dev_subparsers.add_parser(
        "opcodesxml",
        help=f"Generate xml output similar to opcodes.xml in the csound's manual. By default outputs to {RISSET_OPCODESXML}")
    dev_opcodesxml_cmd.add_argument("--outfile", default=None,
                                    help="Set the output file (use 'stdout' to print to stdout)")
    dev_opcodesxml_cmd.set_defaults(func=cmd_dev_opcodesxml)

    dev_codesign_cmd = dev_subparsers.add_parser(
        "codesign", help="Code sign all installed plugins (macos only)")
    dev_codesign_cmd.set_defaults(func=cmd_dev_codesign)

    dev_completions_cmd = dev_subparsers.add_parser(
        "completions", help="Output or install the shell completions (linux and macos only)")
    shellgroup = dev_completions_cmd.add_mutually_exclusive_group()
    shellgroup.add_argument("--fish", dest="shell", action="store_const", const="fish",
                            help="Use the fish shell (default: detect the current shell)")
    shellgroup.add_argument("--bash", dest="shell", action="store_const", const="bash",
                            help="Use the bash shell (default: detect the current shell)")
    shellgroup.add_argument("--zsh", dest="shell", action="store_const", const="zsh",
                            help="Use the zsh shell (default: detect the current shell)")
    dev_completions_cmd.add_argument("--install", action="store_true",
                                     help="Install the completions instead of printing them to stdout")
    dev_completions_cmd.set_defaults(func=cmd_dev_completions)

    # csound: manage the csound installation
    csound_cmd = subparsers.add_parser("csound", help="Manage the csound installation")
    csound_subparsers = csound_cmd.add_subparsers(dest='csound_command')
    csound_install_cmd = csound_subparsers.add_parser("install", help="Install csound")
    flag(csound_install_cmd, "--force", help="Reinstall csound even if it is already installed")
    flag(csound_install_cmd, "--nightly", help="Install the latest nightly Csound build instead of the latest "
                                              "release (macOS and Windows; ignored on Linux)")
    csound_install_cmd.set_defaults(func=cmd_csound_install)


    args = parser.parse_args()
    _session.debug = args.debug
    _session.no_color = args.no_color
    _session.stop_on_errors = args.stop_on_error

    if args.version:
        from importlib.metadata import PackageNotFoundError, version
        try:
            print(version("risset"))
        except PackageNotFoundError:
            print("risset (version unknown, package metadata not found)", file=sys.stderr)
        sys.exit(0)

    if not args.command:
        parser.print_help()
        sys.exit(1)
    elif args.command == 'resetcache':
        cmd_resetcache(args)
        sys.exit(0)
    elif args.command == 'csound':
        if not args.csound_command:
            csound_cmd.print_help()
            sys.exit(1)
        errormsg = args.func(args)
        if errormsg:
            _errormsg(f"Command csound {args.csound_command} failed")
            _errormsg(errormsg)
            sys.exit(1)
        sys.exit(0)
    elif args.command == 'dev':
        if not args.dev_command:
            dev_cmd.print_help()
            sys.exit(1)
        if args.dev_command == 'completions':
            errormsg = cmd_dev_completions(args)
            if errormsg:
                _errormsg(f"Command dev {args.dev_command} failed")
                _errormsg(errormsg)
                sys.exit(1)
            sys.exit(0)

    update = args.update or args.command == 'update'

    try:
        mainindex = MainIndex(update=update, plugins_path=args.user_plugins_path)

    except Exception as e:
        _errormsg("Failed to create main index")
        if _session.debug:
            raise e
        else:
            _errormsg(str(e))
            sys.exit(1)

    if args.command == 'update':
        sys.exit(0)
    else:
        errormsg = args.func(mainindex, args)
        if errormsg:
            _errormsg(f"Command {args.command} failed")
            _errormsg(errormsg)
            sys.exit(1)
        sys.exit(0)


if __name__ == "__main__":
    main()
