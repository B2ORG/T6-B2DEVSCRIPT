"""B2 patch builder: build engine, CLI and Tkinter GUI in one stdlib-only file (Python 3.11+).

Usage::

    compile.pyw                        double-click (pythonw) or ``python compile.pyw``: GUI
    python compile.pyw --cli [opts]    command line; any option implies --cli (see --help)

This file is shared between patches through the T6-B2DEVSCRIPT git submodule and is run
straight from it (``python devscript/compile.pyw``). The patch root is the directory
holding ``b2build.json``: ``--repo-root``, else :func:`find_repo_root` (the directories
above this file, then the directories above the working directory).

The engine owns three concerns:

* Configuration: the tracked project config ``b2build.json`` (:class:`BuildConfig`)
  and the per-developer, gitignored ``.b2local.json`` (:class:`LocalConfig`).
* Managed builds: every variant (``debug``, ``release``, ``dist``) is staged in its
  own ``build/<variant>/`` directory, compiled there with gsc-tool and published to
  ``compiled/<variant>/<patch_file>``. GSC sources are never rewritten beyond the
  debug define toggle and the core inlining, and nothing is written to the repo root.
* Links into the game's script folder (:class:`SymlinkManager`): the compiled patch
  of one variant, plus individually toggled extra files (for example core tests).

The GUI compiles in a background thread (F5 or Ctrl+B), edits the pinned core tag and
local paths, and toggles the game-folder links. ``tkinter`` is imported only when the
GUI starts, so the CLI also runs on headless systems without Tk.
"""

from __future__ import annotations

import argparse
import binascii
import copy
import fnmatch
import hashlib
import json
import os
import queue
import re
import shutil
import stat
import subprocess
import sys
import threading
import time
import traceback
import urllib.error
import urllib.request
import zipfile
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable, Literal, Sequence, cast, get_args

BuildVariant = Literal["debug", "release", "dist"]
PatchLinkChoice = Literal["none", "debug", "release", "dist"]
LinkState = Literal["linked", "broken", "missing", "conflict", "disabled"]
LinkType = Literal["symlink", "hardlink", "file", "none"]

VARIANTS: tuple[BuildVariant, ...] = get_args(BuildVariant)
PATCH_LINK_CHOICES: tuple[PatchLinkChoice, ...] = get_args(PatchLinkChoice)

BUILD_CONFIG_NAME = "b2build.json"
LOCAL_CONFIG_NAME = ".b2local.json"
BUILD_DIR_NAME = "build"
COMPILED_DIR_NAME = "compiled"
CACHE_DIR_NAME = ".cache"
LINK_MANIFEST_NAME = "links.json"

CORE_START_MARKER = "// START CORE HANDLE"
CORE_STOP_MARKER = "// STOP CORE HANDLE"
_CORE_BLOCK_RE = re.compile(r"^\/\/ START CORE HANDLE$.+^\/\/ STOP CORE HANDLE$", re.S | re.M | re.U)
_DIRECTIVE_RE = re.compile(r"#inline|#include")
_COPY_IGNORE = shutil.ignore_patterns(".git", ".github", "__pycache__", "*.pyc")

_WIN = sys.platform == "win32"
_ERROR_PRIVILEGE_NOT_HELD = 1314


def find_repo_root() -> Path | None:
    """The patch root: the nearest directory holding ``b2build.json``, or ``None``.

    The search walks up from this file, so the submodule finds the patch it is checked
    out in, and then up from the working directory, for a standalone builder checkout
    run from inside a patch.
    """
    for start in (Path(__file__).resolve().parent, Path.cwd().resolve()):
        for candidate in (start, *start.parents):
            if (candidate / BUILD_CONFIG_NAME).is_file():
                return candidate
    return None


REPO_ROOT = find_repo_root()
NO_REPO_ROOT_MESSAGE = (
    f"No {BUILD_CONFIG_NAME} found. Run this file from a patch's submodule checkout "
    f"(python devscript/compile.pyw), or pass --repo-root with the patch directory."
)

ProgressCallback = Callable[[BuildVariant, str], None]
ResultCallback = Callable[["BuildResult"], None]


# --------------------------------------------------------------------------------------
# Errors
# --------------------------------------------------------------------------------------


class B2BuildError(Exception):
    """Base class for expected, user-actionable build errors."""


class ConfigError(B2BuildError):
    pass


class CoreSourceError(B2BuildError):
    pass


class CompilerError(B2BuildError):
    pass


class LinkError(B2BuildError):
    pass


# --------------------------------------------------------------------------------------
# Configuration
# --------------------------------------------------------------------------------------


def _require(data: dict[str, Any], key: str, kind: type, where: str) -> Any:
    if key not in data:
        raise ConfigError(f"{where}: missing key '{key}'")
    value = data[key]
    if not isinstance(value, kind):
        raise ConfigError(f"{where}: '{key}' must be {kind.__name__}, got {type(value).__name__}")
    return value


@dataclass
class CoreConfig:
    repo: str
    tag: str
    subdir: str = "core"
    entry_file: str = "b2core.gsc"

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> CoreConfig:
        where = f"{BUILD_CONFIG_NAME} [core]"
        return cls(
            repo=_require(data, "repo", str, where),
            tag=data.get("tag", "") or "",
            subdir=data.get("subdir", "core") or "core",
            entry_file=data.get("entry_file", "b2core.gsc") or "b2core.gsc",
        )

    @property
    def github_slug(self) -> tuple[str, str]:
        """``(owner, repo)`` parsed from the configured GitHub URL."""
        match = re.search(r"github\.com[/:]([^/]+)/([^/]+?)(?:\.git)?/?$", self.repo.strip())
        if not match:
            raise ConfigError(f"core.repo is not a GitHub repository URL: {self.repo!r}")
        return match.group(1), match.group(2)

    def archive_url(self, tag: str) -> str:
        owner, repo = self.github_slug
        return f"https://github.com/{owner}/{repo}/archive/refs/tags/{tag}.zip"


@dataclass
class CompilerConfig:
    tool: str = "gsc-tool.exe"
    tool_linux: str = "gsc-tool"
    min_version: str = "1.6.1"
    game: str = "t6"
    platform: str = "pc"

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> CompilerConfig:
        defaults = cls()
        return cls(**{k: str(data.get(k, getattr(defaults, k))) for k in asdict(defaults)})

    @property
    def tool_name(self) -> str:
        return self.tool if _WIN else self.tool_linux


@dataclass
class ExtraFile:
    """A non-patch file that can be linked into the game script folder.

    ``source`` is relative to the repo root. When it does not exist there and starts
    with the core subdir (``core/...``), it is resolved against the local core checkout.
    ``compile`` is carried for future use; extra files are currently linked as-is.
    """

    id: str
    label: str
    source: str
    target_name: str
    compile: bool = False

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ExtraFile:
        where = f"{BUILD_CONFIG_NAME} [extra_files]"
        return cls(
            id=_require(data, "id", str, where),
            label=data.get("label") or data["id"],
            source=_require(data, "source", str, where),
            target_name=_require(data, "target_name", str, where),
            compile=bool(data.get("compile", False)),
        )


@dataclass
class BuildConfig:
    """Tracked project configuration (``b2build.json``)."""

    patch_name: str
    patch_file: str
    header_file: str
    debug_define: str
    core: CoreConfig
    compiler: CompilerConfig = field(default_factory=CompilerConfig)
    extra_files: list[ExtraFile] = field(default_factory=list)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> BuildConfig:
        where = BUILD_CONFIG_NAME
        return cls(
            patch_name=_require(data, "patch_name", str, where),
            patch_file=_require(data, "patch_file", str, where),
            header_file=_require(data, "header_file", str, where),
            debug_define=data.get("debug_define", "ENABLE_DEBUG") or "ENABLE_DEBUG",
            core=CoreConfig.from_dict(_require(data, "core", dict, where)),
            compiler=CompilerConfig.from_dict(data.get("compiler") or {}),
            extra_files=[ExtraFile.from_dict(e) for e in data.get("extra_files") or []],
        )

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def load(cls, repo_root: Path) -> BuildConfig:
        path = Path(repo_root) / BUILD_CONFIG_NAME
        if not path.is_file():
            raise ConfigError(f"Missing project config: {path}")
        try:
            data = json.loads(path.read_text("utf-8"))
        except json.JSONDecodeError as exc:
            raise ConfigError(f"{path} is not valid JSON: {exc}") from exc
        return cls.from_dict(data)

    def save(self, repo_root: Path) -> Path:
        return _write_json(Path(repo_root) / BUILD_CONFIG_NAME, self.to_dict())

    def extra_by_id(self, extra_id: str) -> ExtraFile | None:
        return next((e for e in self.extra_files if e.id == extra_id), None)


def default_game_scripts_dir() -> str:
    """Default in-game scripts folder on Windows."""
    if _WIN:
        return r"%localappdata%\Plutonium-oldstable\storage\t6\raw\scripts\zm"
    return ""


def expand_path(raw: str) -> Path:
    """Expand environment variables (e.g. ``%localappdata%``) and ``~``."""
    return Path(os.path.expandvars(raw)).expanduser()


@dataclass
class LocalConfig:
    """Per-developer settings (``.b2local.json``, gitignored).

    ``custom_symlinks`` entries are dicts with ``source`` (path), ``target_name`` and
    ``enabled`` (bool); an optional ``label`` is shown by the GUI.
    """

    core_checkout: str = ""
    game_scripts_dir: str = field(default_factory=default_game_scripts_dir)
    active_patch_symlink: PatchLinkChoice = "none"
    enabled_extra_symlinks: dict[str, bool] = field(default_factory=dict)
    custom_symlinks: list[dict[str, Any]] = field(default_factory=list)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> LocalConfig:
        active = data.get("active_patch_symlink", "none") or "none"
        if active not in PATCH_LINK_CHOICES:
            raise ConfigError(
                f"{LOCAL_CONFIG_NAME}: active_patch_symlink must be one of {PATCH_LINK_CHOICES}, got {active!r}"
            )
        if "game_scripts_dir" in data:
            raw_scripts = data["game_scripts_dir"]
            game_scripts = default_game_scripts_dir() if raw_scripts is None else str(raw_scripts)
        else:
            game_scripts = default_game_scripts_dir()
        return cls(
            core_checkout=str(data.get("core_checkout", "") or ""),
            game_scripts_dir=game_scripts,
            active_patch_symlink=cast(PatchLinkChoice, active),
            enabled_extra_symlinks={str(k): bool(v) for k, v in (data.get("enabled_extra_symlinks") or {}).items()},
            custom_symlinks=[dict(c) for c in data.get("custom_symlinks") or []],
        )

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def load(cls, repo_root: Path) -> LocalConfig:
        path = Path(repo_root) / LOCAL_CONFIG_NAME
        if not path.is_file():
            return cls()
        try:
            return cls.from_dict(json.loads(path.read_text("utf-8")))
        except json.JSONDecodeError as exc:
            raise ConfigError(f"{path} is not valid JSON: {exc}") from exc

    def save(self, repo_root: Path) -> Path:
        return _write_json(Path(repo_root) / LOCAL_CONFIG_NAME, self.to_dict())


def _write_json(path: Path, data: Any) -> Path:
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(data, indent=2) + "\n", "utf-8")
    os.replace(tmp, path)
    return path


# --------------------------------------------------------------------------------------
# Results
# --------------------------------------------------------------------------------------


@dataclass
class BuildResult:
    variant: BuildVariant
    success: bool = False
    output_path: Path | None = None
    crc32: str | None = None
    sha256: str | None = None
    log: list[str] = field(default_factory=list)
    error: str | None = None
    core_source: str = ""
    duration_sec: float = 0.0
    warnings: list[str] = field(default_factory=list)


# --------------------------------------------------------------------------------------
# Pure text transforms
# --------------------------------------------------------------------------------------


def set_debug_define(text: str, name: str, enabled: bool) -> tuple[str, str]:
    """Activate or comment out ``#define <name>`` in a header.

    Returns the new text and a short description of what changed.
    """
    pattern = re.compile(
        rf"^(?P<indent>[ \t]*)(?P<comment>//[ \t]*)?#define[ \t]+{re.escape(name)}\b(?P<rest>[^\r\n]*)$", re.M
    )
    matches = list(pattern.finditer(text))
    active = [m for m in matches if not m.group("comment")]
    if enabled:
        if active:
            return text, f"{name} kept active (from source)"
        if matches:
            m = matches[0]
            line = f"{m.group('indent')}#define {name}{m.group('rest')}"
            return text[: m.start()] + line + text[m.end() :], f"uncommented #define {name}"
        return f"#define {name}\n" + text, f"inserted #define {name} at top"
    if not active:
        return text, f"{name} already disabled in source"
    out = pattern.sub(
        lambda m: m.group(0) if m.group("comment") else f"{m.group('indent')}// #define {name}{m.group('rest')}",
        text,
    )
    return out, f"disabled {name} (commented out)"


def inline_core(patch_text: str, core_text: str) -> str:
    """Replace the ``// START CORE HANDLE`` .. ``// STOP CORE HANDLE`` block with core.

    Same dedup rule as the original compile script: a core line containing ``#inline`` or
    ``#include`` is dropped when that exact line already appears in the patch outside the
    marker block. Lines are inserted verbatim, without added indentation.
    """
    match = _CORE_BLOCK_RE.search(patch_text)
    if match is None:
        raise B2BuildError(f"Patch is missing core markers ('{CORE_START_MARKER}' / '{CORE_STOP_MARKER}')")
    before, after = patch_text[: match.start()], patch_text[match.end() :]
    outside = before + after
    kept = [
        line for line in core_text.splitlines(keepends=True) if _DIRECTIVE_RE.search(line) is None or line not in outside
    ]
    body = "".join(kept)
    if body and not body.endswith("\n"):
        body += "\n"
    # `after` starts with the newline that ended the STOP marker line.
    return f"{before}{body}{after.removeprefix(chr(10))}"


# --------------------------------------------------------------------------------------
# gsc-tool
# --------------------------------------------------------------------------------------


def _subprocess_kwargs() -> dict[str, Any]:
    if _WIN:
        return {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)}
    return {}


def _version_tuple(text: str) -> tuple[int, ...]:
    return tuple(int(p) for p in re.findall(r"\d+", text))


class GscTool:
    def __init__(self, path: Path, config: CompilerConfig) -> None:
        self.path = path
        self.config = config
        self._version: str | None = None

    @classmethod
    def locate(cls, repo_root: Path, config: CompilerConfig) -> GscTool:
        candidate = Path(repo_root) / config.tool_name
        if candidate.is_file():
            return cls(candidate, config)
        found = shutil.which(config.tool_name)
        if found:
            return cls(Path(found), config)
        raise CompilerError(f"Compiler not found: put {config.tool_name} in {repo_root} or on PATH")

    def _run(self, args: Sequence[str], cwd: Path | None = None, timeout: int = 120) -> subprocess.CompletedProcess[str]:
        try:
            return subprocess.run(
                [str(self.path), *args],
                cwd=cwd,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout,
                **_subprocess_kwargs(),
            )
        except subprocess.TimeoutExpired as exc:
            raise CompilerError(f"{self.path.name} {' '.join(args)} timed out after {timeout}s") from exc
        except OSError as exc:
            raise CompilerError(f"Could not run {self.path}: {exc}") from exc

    @property
    def version(self) -> str:
        if self._version is None:
            proc = self._run(["-v"], timeout=30)
            match = re.search(r"gsc tool ([0-9.]+)", proc.stdout, re.I)
            if match is None:
                raise CompilerError(f"Could not read {self.path.name} version from: {proc.stdout.strip()!r}")
            self._version = match.group(1)
        return self._version

    def check_version(self) -> str:
        version = self.version
        minimum = self.config.min_version
        have, need = _version_tuple(version), _version_tuple(minimum)
        if have[: len(need)] < need:
            raise CompilerError(f"gsc-tool {version} is too old, minimum is {minimum}")
        return version

    def run_mode(
        self,
        mode: Literal["parse", "comp"],
        file: str,
        cwd: Path,
        on_output: Callable[[str], None] | None = None,
    ) -> str:
        args = ["-m", mode, "-g", self.config.game, "-s", self.config.platform, file]
        proc = self._run(args, cwd=cwd)
        output = proc.stdout.strip()
        if output and on_output is not None:
            on_output(output)
        if "[ERROR]" in proc.stdout or proc.returncode != 0:
            detail = f"\n{output}" if (output and on_output is None) else ""
            raise CompilerError(f"gsc-tool {mode} failed for {file} (exit {proc.returncode}){detail}")
        return output

    def parsed_path(self, cwd: Path, file_name: str) -> Path:
        return cwd / "parsed" / self.config.game / file_name

    def compiled_path(self, cwd: Path, file_name: str) -> Path:
        return cwd / "compiled" / self.config.game / file_name


# --------------------------------------------------------------------------------------
# Filesystem helpers
# --------------------------------------------------------------------------------------


def _rmtree(path: Path) -> None:
    def _retry_writable(func: Callable[..., Any], target: str, *_: Any) -> None:
        os.chmod(target, stat.S_IWRITE)
        func(target)

    if not path.exists() and not path.is_symlink():
        return
    if path.is_symlink() or path.is_file():
        path.unlink()
        return
    if sys.version_info >= (3, 12):
        shutil.rmtree(path, onexc=_retry_writable)
    else:  # pragma: no cover - 3.11 path
        shutil.rmtree(path, onerror=_retry_writable)


def _iter_source_files(root: Path, patterns: Iterable[str] = ("*.gsc", "*.gsh")) -> dict[str, Path]:
    pats = tuple(patterns)
    files: dict[str, Path] = {}
    for path in root.rglob("*"):
        rel = path.relative_to(root)
        if any(part in (".git", ".github") for part in rel.parts) or not path.is_file():
            continue
        if any(fnmatch.fnmatch(path.name, p) for p in pats):
            files[rel.as_posix()] = path
    return files


def diff_trees(local: Path, remote: Path) -> list[str]:
    """Differences between two core trees, limited to .gsc/.gsh files."""
    a, b = _iter_source_files(local), _iter_source_files(remote)
    diffs: list[str] = []
    for rel in sorted(a.keys() | b.keys()):
        if rel not in b:
            diffs.append(f"only in local: {rel}")
        elif rel not in a:
            diffs.append(f"only in tag: {rel}")
        elif a[rel].read_bytes().replace(b"\r\n", b"\n") != b[rel].read_bytes().replace(b"\r\n", b"\n"):
            diffs.append(f"changed: {rel}")
    return diffs


def data_hashes(data: bytes) -> tuple[str, str]:
    return f"{binascii.crc32(data) & 0xFFFFFFFF:08X}", hashlib.sha256(data).hexdigest()


def gsc_crc32(text: str) -> tuple[int, str]:
    """GSC ``crc32(text)``: IEEE CRC-32 of the UTF-8 bytes as ``(signed int32, "XXXXXXXX")``.

    gsc-tool rejects hex literals above 0x7FFFFFFF, so GSC source needs the signed decimal.
    """
    value = binascii.crc32(text.encode("utf-8")) & 0xFFFFFFFF
    signed = value - (1 << 32) if value >= (1 << 31) else value
    return signed, f"{value:08X}"


# OP_Switch only accepts int cases up to 0x7FFFFF (they are encoded as array indices),
# so switch hashes are crc32 masked to 23 bits: SWITCH_HASH(s) = crc32(s) & 0x7FFFFF.
SWITCH_HASH_MASK = 0x7FFFFF


def gsc_switch_hash(text: str) -> tuple[int, str]:
    """GSC ``SWITCH_HASH(text)``: ``crc32(text) & 0x7FFFFF`` as ``(int, "XXXXXX")``, usable as a switch case."""
    value = binascii.crc32(text.encode("utf-8")) & SWITCH_HASH_MASK
    return value, f"{value:06X}"


def file_hashes(path: Path) -> tuple[str, str]:
    return data_hashes(path.read_bytes())


def _write_in_place(path: Path, data: bytes) -> None:
    """Overwrite ``path`` keeping its file identity, so existing hardlinks see the new bytes."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "r+b" if path.is_file() else "wb") as fh:
        fh.write(data)
        fh.truncate()


# --------------------------------------------------------------------------------------
# Core archive cache (dist)
# --------------------------------------------------------------------------------------


class CoreArchiveCache:
    """Downloads and caches GitHub tag archives under ``.cache/core/<tag>/``."""

    def __init__(self, cache_root: Path, core: CoreConfig) -> None:
        self.cache_root = cache_root
        self.core = core

    @staticmethod
    def _safe_tag(tag: str) -> str:
        if not re.fullmatch(r"[A-Za-z0-9._\-/+]+", tag) or ".." in tag:
            raise ConfigError(f"core.tag contains unsupported characters: {tag!r}")
        return tag.replace("/", "_")

    def fetch(self, tag: str, refresh: bool = False, log: Callable[[str], None] = lambda _: None) -> Path:
        """Return the directory that contains ``core.entry_file`` for ``tag``."""
        tag_dir = self.cache_root / "core" / self._safe_tag(tag)
        tree = tag_dir / "tree"
        marker = tag_dir / ".complete"
        if refresh and tag_dir.exists():
            log(f"Refreshing cache {tag_dir}")
            _rmtree(tag_dir)
        if marker.is_file() and tree.is_dir():
            log(f"Using cached core {tag} from {tag_dir}")
        else:
            _rmtree(tag_dir)
            tag_dir.mkdir(parents=True)
            archive = tag_dir / "source.zip"
            url = self.core.archive_url(tag)
            log(f"Downloading {url}")
            try:
                self._download(url, archive, tag)
                self._extract_stripped(archive, tree)
            except BaseException:
                _rmtree(tag_dir)  # leave no half-populated cache behind
                raise
            marker.write_text(url + "\n", "utf-8")
        return self.locate_core_root(tree)

    def locate_core_root(self, tree: Path) -> Path:
        for candidate in (tree / self.core.subdir, tree):
            if (candidate / self.core.entry_file).is_file():
                return candidate
        raise CoreSourceError(
            f"Archive for core tag does not contain {self.core.entry_file} at its root or in {self.core.subdir}/"
        )

    @staticmethod
    def _download(url: str, dest: Path, tag: str) -> None:
        request = urllib.request.Request(url, headers={"User-Agent": "b2builder"})
        tmp = dest.with_name(dest.name + ".part")
        try:
            with urllib.request.urlopen(request, timeout=60) as response, open(tmp, "wb") as fh:
                shutil.copyfileobj(response, fh)
        except urllib.error.HTTPError as exc:
            tmp.unlink(missing_ok=True)
            if exc.code == 404:
                raise CoreSourceError(f"Core tag {tag!r} not found ({url} returned 404)") from exc
            raise CoreSourceError(f"Downloading {url} failed: HTTP {exc.code}") from exc
        except (urllib.error.URLError, OSError) as exc:
            tmp.unlink(missing_ok=True)
            raise CoreSourceError(f"Downloading {url} failed: {exc}") from exc
        os.replace(tmp, dest)

    @staticmethod
    def _extract_stripped(archive: Path, dest: Path) -> None:
        """Extract ``archive`` into ``dest``, dropping GitHub's single top-level folder."""
        staging = dest.with_name(dest.name + ".extract")
        _rmtree(staging)
        staging.mkdir(parents=True)
        root = staging.resolve()
        try:
            with zipfile.ZipFile(archive) as zf:
                for member in zf.infolist():
                    target = (staging / member.filename).resolve()
                    if not target.is_relative_to(root):
                        raise CoreSourceError(f"Refusing unsafe path in archive: {member.filename}")
                zf.extractall(staging)
        except zipfile.BadZipFile as exc:
            raise CoreSourceError(f"Downloaded archive is not a valid zip: {archive}") from exc
        entries = list(staging.iterdir())
        top = entries[0] if len(entries) == 1 and entries[0].is_dir() else staging
        _rmtree(dest)
        if top is staging:
            staging.rename(dest)
        else:
            top.rename(dest)
            _rmtree(staging)


# --------------------------------------------------------------------------------------
# Core tags
# --------------------------------------------------------------------------------------

TAG_SOURCE_GITHUB = "GitHub"
TAG_SOURCE_LS_REMOTE = "git ls-remote"
TAG_SOURCE_LOCAL = "local checkout"


def _tag_sort_key(tag: str) -> tuple[int, tuple[int, ...], int, str]:
    """Version-aware key: ``v1.10.0`` > ``v1.2.0``; a release sorts above its pre-releases."""
    match = re.search(r"\d+(?:\.\d+)*", tag)
    if not match:
        return (0, (), 0, tag)
    numbers = tuple(int(part) for part in match.group().split("."))
    suffix = tag[match.end() :]
    return (1, numbers, 0 if suffix else 1, tag)


def sort_tags(tags: Iterable[str]) -> list[str]:
    """Deduplicate and sort tags newest first, keeping the original tag strings."""
    return sorted({t for t in tags if t}, key=_tag_sort_key, reverse=True)


def _git_env() -> dict[str, str]:
    # Never let git or a credential helper wait for input (private repos would hang otherwise).
    return {**os.environ, "GIT_TERMINAL_PROMPT": "0", "GCM_INTERACTIVE": "never"}


def _github_api_tags(owner: str, repo: str, timeout: float) -> list[str]:
    tags: list[str] = []
    url: str | None = f"https://api.github.com/repos/{owner}/{repo}/tags?per_page=100"
    for _ in range(10):  # 1000 tags is plenty; stops runaway pagination
        if url is None:
            break
        request = urllib.request.Request(
            url, headers={"User-Agent": "b2builder", "Accept": "application/vnd.github+json"}
        )
        with urllib.request.urlopen(request, timeout=timeout) as response:
            payload = json.loads(response.read().decode("utf-8"))
            link = response.headers.get("Link", "") or ""
        if not isinstance(payload, list):
            raise ValueError("unexpected GitHub API response")
        tags.extend(str(item["name"]) for item in payload if isinstance(item, dict) and item.get("name"))
        match = re.search(r'<([^>]+)>;\s*rel="next"', link)
        url = match.group(1) if match else None
    return tags


def _run_git(args: list[str], timeout: float) -> str:
    try:
        proc = subprocess.run(
            ["git", *args], capture_output=True, text=True, timeout=timeout, env=_git_env(),
            stdin=subprocess.DEVNULL, **_subprocess_kwargs(),
        )
    except FileNotFoundError as exc:
        raise RuntimeError("git is not installed") from exc
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(f"git timed out after {timeout:.0f}s") from exc
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout).strip().splitlines()
        raise RuntimeError(detail[-1] if detail else f"git exited with {proc.returncode}")
    return proc.stdout


def _describe_fetch_error(exc: BaseException) -> str:
    if isinstance(exc, urllib.error.HTTPError):
        if exc.code == 403:
            return "HTTP 403, rate limited"
        if exc.code == 404:
            return "HTTP 404, private or missing repo"
        return f"HTTP {exc.code}"
    if isinstance(exc, urllib.error.URLError):
        return f"offline? {exc.reason}"
    return str(exc) or type(exc).__name__


def fetch_core_tags(core_cfg: CoreConfig, local_core: Path | None = None, timeout: float = 8.0) -> tuple[list[str], str]:
    """List the tags of ``core_cfg.repo``, newest first, as ``(tags, source_label)``.

    Sources, in order: the GitHub REST API, ``git ls-remote`` against ``core.repo``,
    then ``git tag`` in ``local_core`` (which may be stale). The label names the source
    that answered, plus why earlier sources were skipped. Raises :class:`CoreSourceError`
    when every source fails. Does network I/O: call it off the GUI thread.
    """
    problems: list[str] = []

    def label(source: str) -> str:
        return f"{source} ({'; '.join(problems)})" if problems else source

    try:
        owner, repo = core_cfg.github_slug
        return sort_tags(_github_api_tags(owner, repo, timeout)), label(TAG_SOURCE_GITHUB)
    except (ConfigError, OSError, ValueError, KeyError) as exc:  # URLError/HTTPError are OSErrors
        problems.append(f"GitHub API: {_describe_fetch_error(exc)}")

    try:
        out = _run_git(["ls-remote", "--tags", "--refs", core_cfg.repo.strip()], timeout=max(timeout, 15.0))
        tags = [line.split("refs/tags/", 1)[1].strip() for line in out.splitlines() if "refs/tags/" in line]
        return sort_tags(tags), label(TAG_SOURCE_LS_REMOTE)
    except RuntimeError as exc:
        problems.append(f"ls-remote: {exc}")

    if local_core is not None and str(local_core).strip() and local_core.is_dir():
        try:
            out = _run_git(["-C", str(local_core), "tag", "--sort=-v:refname"], timeout=timeout)
            return sort_tags(out.split()), label(TAG_SOURCE_LOCAL)
        except RuntimeError as exc:
            problems.append(f"local checkout: {exc}")

    raise CoreSourceError("Could not list core tags: " + "; ".join(problems))


# --------------------------------------------------------------------------------------
# Builder
# --------------------------------------------------------------------------------------


class _VariantLog:
    def __init__(self, result: BuildResult, callback: ProgressCallback | None) -> None:
        self.result = result
        self.callback = callback

    def __call__(self, message: str, source: str = "builder") -> None:
        prefix = f"[{source}] " if source else ""
        for line in message.splitlines() or [""]:
            formatted = f"{prefix}{line}"
            self.result.log.append(formatted)
            if self.callback is not None:
                self.callback(self.result.variant, formatted)

    def tool(self, message: str) -> None:
        self(message, source="gsc-tool")

    def warn(self, message: str, source: str = "builder") -> None:
        self.result.warnings.append(message)
        self(f"WARNING: {message}", source=source)


class B2Builder:
    def __init__(
        self,
        repo_root: Path | str,
        build_config: BuildConfig | None = None,
        local_config: LocalConfig | None = None,
        core_override: Path | str | None = None,
    ) -> None:
        self.repo_root = Path(repo_root).resolve()
        self.config = build_config or BuildConfig.load(self.repo_root)
        self.local = local_config or LocalConfig.load(self.repo_root)
        self.core_override = Path(core_override) if core_override else None
        self._gsc_tool: GscTool | None = None

    # ---- paths -------------------------------------------------------------------

    @property
    def build_root(self) -> Path:
        return self.repo_root / BUILD_DIR_NAME

    @property
    def cache_root(self) -> Path:
        return self.repo_root / CACHE_DIR_NAME

    def build_dir(self, variant: BuildVariant) -> Path:
        return self.build_root / variant

    def output_path(self, variant: BuildVariant) -> Path:
        return self.repo_root / COMPILED_DIR_NAME / variant / self.config.patch_file

    # ---- core sources ------------------------------------------------------------

    def _core_candidates(self) -> list[Path]:
        subdir, out = self.config.core.subdir, []
        if self.core_override is not None:
            out += [self.core_override / subdir, self.core_override]
        out.append(self.repo_root / subdir)
        if self.local.core_checkout:
            checkout = Path(self.local.core_checkout).expanduser()
            out += [checkout / subdir, checkout]
        return out

    def resolve_local_core(self) -> Path:
        """Directory holding the local core entry file (used by debug/release)."""
        entry = self.config.core.entry_file
        for candidate in self._core_candidates():
            if (candidate / entry).is_file():
                return candidate.resolve()
        tried = "\n  ".join(str(c) for c in self._core_candidates())
        raise CoreSourceError(
            f"Local core checkout not found (no {entry} in any of):\n  {tried}\n"
            f"Set core_checkout in {LOCAL_CONFIG_NAME} to your T6-B2CORE clone."
        )

    def fetch_dist_core(self, refresh_cache: bool = False, log: Callable[[str], None] = lambda _: None) -> Path:
        tag = self.config.core.tag.strip()
        if not tag:
            raise ConfigError(
                f"dist needs a pinned core version: core.tag is empty in {BUILD_CONFIG_NAME}. "
                "Set it to a T6-B2CORE release tag."
            )
        return CoreArchiveCache(self.cache_root, self.config.core).fetch(tag, refresh=refresh_cache, log=log)

    # ---- compiler ----------------------------------------------------------------

    def gsc_tool(self) -> GscTool:
        if self._gsc_tool is None:
            tool = GscTool.locate(self.repo_root, self.config.compiler)
            tool.check_version()
            self._gsc_tool = tool
        return self._gsc_tool

    # ---- builds ------------------------------------------------------------------

    def build_all(
        self,
        variants: Sequence[BuildVariant] = VARIANTS,
        refresh_cache: bool = False,
        keep_build: bool = False,
        on_progress: ProgressCallback | None = None,
        on_result: ResultCallback | None = None,
    ) -> list[BuildResult]:
        """Build each variant independently; a failure never stops the others."""
        results: list[BuildResult] = []
        try:
            for variant in variants:
                result = self.build_variant(
                    variant, refresh_cache=refresh_cache, keep_build=keep_build, on_progress=on_progress
                )
                results.append(result)
                if on_result is not None:
                    on_result(result)
        finally:
            if not keep_build:
                self._clear_dir_safely(self.build_root)
        return results

    def build_variant(
        self,
        variant: BuildVariant,
        refresh_cache: bool = False,
        keep_build: bool = False,
        on_progress: ProgressCallback | None = None,
    ) -> BuildResult:
        """Build one variant. Never raises; failures are reported in the result."""
        result = BuildResult(variant=variant)
        log = _VariantLog(result, on_progress)
        started = time.perf_counter()
        stage: Path | None = None
        try:
            if variant not in VARIANTS:
                raise B2BuildError(f"Unknown variant {variant!r}, expected one of {VARIANTS}")
            stage = self.build_dir(variant)
            self._build(variant, result, log, refresh_cache)
            result.success = True
            log(f"OK crc32={result.crc32} sha256={result.sha256}")
        except B2BuildError as exc:
            result.error = str(exc)
            log(f"FAILED: {exc}")
        except Exception as exc:  # unexpected; keep other variants going
            result.error = f"{type(exc).__name__}: {exc}"
            log(f"FAILED (unexpected): {result.error}")
        finally:
            if keep_build:
                if stage is not None and stage.exists():
                    log(f"Preserved staging directory {stage.relative_to(self.repo_root)}")
            else:
                if stage is not None and stage.parent == self.build_root:
                    self._clear_dir_safely(stage, log)
                if self.build_root.is_dir() and not any(self.build_root.iterdir()):
                    self._clear_dir_safely(self.build_root, log)
            result.duration_sec = round(time.perf_counter() - started, 3)
        if result.success:
            self._refresh_active_link(variant, log)
        return result

    @staticmethod
    def _clear_dir_safely(path: Path, log: _VariantLog | None = None) -> None:
        try:
            _rmtree(path)
        except OSError as exc:
            if log is not None:
                log.warn(f"Could not clean build directory {path}: {exc}")

    def _build(self, variant: BuildVariant, result: BuildResult, log: _VariantLog, refresh_cache: bool) -> None:
        cfg = self.config
        stage = self.build_dir(variant)
        if stage.parent != self.build_root:
            raise B2BuildError(f"Refusing to stage outside {self.build_root}")

        # Resolve the core source first so config problems fail fast.
        if variant == "dist":
            core_dir = self.fetch_dist_core(refresh_cache, log)
            result.core_source = f"github:{'/'.join(cfg.core.github_slug)}@{cfg.core.tag.strip()}"
            self._warn_if_local_core_differs(core_dir, log)
        else:
            core_dir = self.resolve_local_core()
            result.core_source = f"local:{core_dir}"
        log(f"Core source: {result.core_source}")

        tool = self.gsc_tool()

        log(f"Staging in {stage.relative_to(self.repo_root)}")
        _rmtree(stage)
        stage.mkdir(parents=True)
        for name in self._root_files_to_stage():
            shutil.copy2(self.repo_root / name, stage / name)
        shutil.copytree(core_dir, stage / cfg.core.subdir, ignore=_COPY_IGNORE)
        # Also stage core .gsh headers at the build root so #inline b2core; and #inline core\b2core; both resolve.
        for gsh in sorted((stage / cfg.core.subdir).glob("*.gsh")):
            dest = stage / gsh.name
            if not dest.exists():
                shutil.copy2(gsh, dest)

        header = stage / cfg.header_file
        header_text, change = set_debug_define(header.read_text("utf-8-sig"), cfg.debug_define, variant == "debug")
        header.write_text(header_text, "utf-8", newline="")
        # Replace any dummy stub header inside build/<variant>/core/ with the patch's real staged header.
        shutil.copy2(header, stage / cfg.core.subdir / cfg.header_file)
        log(f"{cfg.header_file}: {change}")

        patch = stage / cfg.patch_file
        core_text = (stage / cfg.core.subdir / cfg.core.entry_file).read_text("utf-8-sig")
        patch.write_text(inline_core(patch.read_text("utf-8-sig"), core_text), "utf-8", newline="")
        log(f"Inlined {cfg.core.subdir}/{cfg.core.entry_file} into {cfg.patch_file}")

        log(f"Running gsc-tool {tool.version} (parse)")
        tool.run_mode("parse", cfg.patch_file, stage, on_output=log.tool)
        parsed = tool.parsed_path(stage, cfg.patch_file)
        if not parsed.is_file():
            raise CompilerError(f"gsc-tool parse produced no output at {parsed}")

        log(f"Running gsc-tool {tool.version} (comp)")
        parsed_rel = parsed.relative_to(stage).as_posix()
        tool.run_mode("comp", parsed_rel, stage, on_output=log.tool)
        compiled = tool.compiled_path(stage, cfg.patch_file)
        if not compiled.is_file():
            raise CompilerError(f"gsc-tool comp produced no output at {compiled}")

        data = compiled.read_bytes()
        output = self.output_path(variant)
        _write_in_place(output, data)
        result.output_path = output
        result.crc32, result.sha256 = data_hashes(data)
        log(f"Wrote {output.relative_to(self.repo_root)} ({len(data)} bytes)")

    def _root_files_to_stage(self) -> list[str]:
        cfg = self.config
        names = [cfg.patch_file, cfg.header_file]
        names += sorted(p.name for p in self.repo_root.glob("*.gsh") if p.name not in names)
        for name in names:
            if not (self.repo_root / name).is_file():
                raise ConfigError(f"Missing source file: {self.repo_root / name}")
        return names

    def _warn_if_local_core_differs(self, dist_core: Path, log: _VariantLog) -> None:
        try:
            local = self.resolve_local_core()
        except CoreSourceError:
            log("No local core checkout to compare against the pinned tag")
            return
        diffs = diff_trees(local, dist_core)
        if diffs:
            shown = "; ".join(diffs[:10]) + (f"; +{len(diffs) - 10} more" if len(diffs) > 10 else "")
            log.warn(
                f"local core ({local}) differs from tag {self.config.core.tag}: {shown}. "
                "debug/release builds use the local core, dist uses the tag."
            )
        else:
            log(f"Local core matches tag {self.config.core.tag}")

    def _refresh_active_link(self, variant: BuildVariant, log: _VariantLog) -> None:
        if self.local.active_patch_symlink != variant or not self.local.game_scripts_dir:
            return
        try:
            status = self.links().sync_patch_symlink(variant)
            log(f"Game link {status.target}: {status.state} ({status.link_type})")
        except B2BuildError as exc:
            log.warn(f"could not refresh game link: {exc}")

    def links(self) -> SymlinkManager:
        return SymlinkManager(self)


# --------------------------------------------------------------------------------------
# Links into the game's script folder
# --------------------------------------------------------------------------------------


@dataclass
class LinkStatus:
    """State of one link in the game scripts folder.

    state:
      linked    target is a symlink or hardlink to the source
      broken    target is a link we manage but its source is gone or stale
      missing   the source file does not exist (nothing to link yet)
      conflict  target is occupied by something we do not manage
      disabled  no link at the target (or no game scripts folder configured)
    """

    state: LinkState
    link_type: LinkType
    target: Path | None
    source: Path | None
    detail: str = ""


@dataclass
class LinkReport:
    name: str
    status: LinkStatus | None
    error: str | None = None


class SymlinkManager:
    def __init__(self, builder: B2Builder) -> None:
        self.builder = builder
        self.config = builder.config
        self.local = builder.local
        self._manifest_path = builder.cache_root / LINK_MANIFEST_NAME

    # ---- paths -------------------------------------------------------------------

    @property
    def scripts_dir(self) -> Path | None:
        raw = self.local.game_scripts_dir.strip()
        return expand_path(raw) if raw else None

    def target_path(self, target_name: str) -> Path | None:
        if Path(target_name).name != target_name:
            raise LinkError(f"target_name must be a plain file name, got {target_name!r}")
        return self.scripts_dir / target_name if self.scripts_dir else None

    def patch_source(self, variant: BuildVariant) -> Path:
        return self.builder.output_path(variant)

    def extra_source(self, extra: ExtraFile) -> Path:
        direct = self.builder.repo_root / extra.source
        if direct.exists():
            return direct
        parts = Path(extra.source).parts
        if parts and parts[0] == self.config.core.subdir:
            try:
                return self.builder.resolve_local_core().joinpath(*parts[1:])
            except CoreSourceError:
                pass
        return direct

    # ---- manifest of links we created (lets us recognise stale hardlinks) --------

    def _manifest(self) -> dict[str, str]:
        try:
            return dict(json.loads(self._manifest_path.read_text("utf-8")))
        except (OSError, ValueError):
            return {}

    def _remember(self, target: Path, source: Path | None) -> None:
        manifest = self._manifest()
        key = os.path.normcase(str(target))
        if source is None:
            manifest.pop(key, None)
        else:
            manifest[key] = str(source)
        self._manifest_path.parent.mkdir(parents=True, exist_ok=True)
        _write_json(self._manifest_path, manifest)

    def _is_managed(self, target: Path) -> bool:
        return os.path.normcase(str(target)) in self._manifest()

    # ---- status ------------------------------------------------------------------

    def get_symlink_status(self, source_path: Path | str, target_name: str) -> LinkStatus:
        source = Path(source_path)
        target = self.target_path(target_name)
        if target is None:
            return LinkStatus("disabled", "none", None, source, "game scripts folder not configured")
        if target.is_symlink():
            link_dest = Path(os.readlink(target))
            if not target.exists():
                return LinkStatus("broken", "symlink", target, source, f"points to missing {link_dest}")
            if source.exists() and os.path.samefile(target, source):
                return LinkStatus("linked", "symlink", target, source)
            return LinkStatus("conflict", "symlink", target, source, f"points to {link_dest}")
        if target.exists():
            if source.exists() and os.path.samefile(target, source):
                return LinkStatus("linked", "hardlink", target, source)
            if self._is_managed(target):
                return LinkStatus("broken", "hardlink", target, source, "stale hardlink (source was replaced)")
            return LinkStatus("conflict", "file", target, source, "a regular file occupies the target")
        if not source.exists():
            return LinkStatus("missing", "none", target, source, "source file does not exist")
        return LinkStatus("disabled", "none", target, source)

    # ---- mutation ----------------------------------------------------------------

    def _replaceable(self, status: LinkStatus, also_ours: Iterable[Path] = ()) -> bool:
        if status.state in ("linked", "broken", "disabled", "missing"):
            return True
        if status.state == "conflict" and status.target is not None:
            if status.link_type == "symlink":
                dest = Path(os.readlink(status.target))
                return any(p.exists() and dest.exists() and os.path.samefile(dest, p) for p in also_ours) or (
                    self._is_managed(status.target)
                )
            return any(p.exists() and os.path.samefile(status.target, p) for p in also_ours)
        return False

    def _remove_target(self, target: Path) -> None:
        if target.is_symlink() or target.exists():
            target.unlink()
        self._remember(target, None)

    def set_file_symlink(
        self,
        source_path: Path | str,
        target_name: str,
        enabled: bool,
        *,
        also_ours: Iterable[Path] = (),
    ) -> LinkStatus:
        """Create (``enabled``) or remove a link ``<game_scripts_dir>/<target_name>``.

        Links pointing at ``source_path`` or any of ``also_ours`` are replaced/removed;
        anything else at the target is left alone and reported as a conflict error.
        """
        source = Path(source_path).resolve()
        target = self.target_path(target_name)
        if target is None:
            if enabled:
                raise LinkError(f"Set game_scripts_dir in {LOCAL_CONFIG_NAME} before enabling links")
            return self.get_symlink_status(source, target_name)
        ours = [Path(p) for p in also_ours]
        status = self.get_symlink_status(source, target_name)

        if not enabled:
            if status.state == "conflict" and not self._replaceable(status, ours):
                return status  # never delete files we did not create
            if status.link_type != "none":
                self._remove_target(target)
            return self.get_symlink_status(source, target_name)

        if not source.is_file():
            raise LinkError(f"Cannot link {target_name}: source {source} does not exist (build it first?)")
        if status.state == "linked" and (status.link_type == "symlink" or os.path.samefile(target, source)):
            self._remember(target, source)
            return status
        if not self._replaceable(status, ours):
            raise LinkError(f"{target} already exists and is not managed by b2builder ({status.detail}); move it away first")
        scripts_dir = target.parent
        if not scripts_dir.is_dir():
            raise LinkError(f"Game scripts folder does not exist: {scripts_dir}")
        if status.link_type != "none":
            target.unlink()
        link_type = self._make_link(source, target)
        self._remember(target, source)
        result = self.get_symlink_status(source, target_name)
        if result.link_type != link_type:  # pragma: no cover - defensive
            result.detail = f"created {link_type}"
        return result

    @staticmethod
    def _make_link(source: Path, target: Path) -> LinkType:
        try:
            os.symlink(source, target)
            return "symlink"
        except OSError as exc:
            if not (_WIN and getattr(exc, "winerror", None) == _ERROR_PRIVILEGE_NOT_HELD):
                raise LinkError(f"Could not create symlink {target} -> {source}: {exc}") from exc
        if os.path.splitdrive(source)[0].lower() != os.path.splitdrive(target)[0].lower():
            raise LinkError(
                "Windows refused to create a symlink (Developer Mode is off and not running as admin), and a hardlink "
                f"is impossible across drives ({source.drive} -> {target.drive}). Enable Developer Mode "
                "(Settings > System > For developers), run as administrator, or keep the repo on the same drive as the game."
            )
        try:
            os.link(source, target)
        except OSError as exc:
            raise LinkError(f"Could not create hardlink {target} -> {source}: {exc}") from exc
        return "hardlink"

    # ---- higher level ------------------------------------------------------------

    def patch_status(self, variant: BuildVariant | None = None) -> LinkStatus:
        chosen = variant or self.local.active_patch_symlink
        source = self.patch_source(chosen if chosen != "none" else "release")
        status = self.get_symlink_status(source, self.config.patch_file)
        if chosen == "none" and status.state == "missing":
            status.state = "disabled"
        return status

    def sync_patch_symlink(self, variant: PatchLinkChoice) -> LinkStatus:
        """Point ``<game_scripts_dir>/<patch_file>`` at ``compiled/<variant>/`` or remove it."""
        if variant not in PATCH_LINK_CHOICES:
            raise LinkError(f"Unknown patch link choice {variant!r}")
        all_outputs = [self.patch_source(v) for v in VARIANTS]
        if variant == "none":
            # Remove whichever variant link is present, but never a foreign file.
            source = next((p for p in all_outputs if p.exists()), all_outputs[0])
            status = self.set_file_symlink(source, self.config.patch_file, False, also_ours=all_outputs)
            if status.state == "missing":
                status.state = "disabled"
            return status
        return self.set_file_symlink(self.patch_source(variant), self.config.patch_file, True, also_ours=all_outputs)

    def sync_all(self) -> list[LinkReport]:
        """Apply the patch link and every extra/custom link from the local config."""
        reports: list[LinkReport] = []

        def apply(name: str, action: Callable[[], LinkStatus]) -> None:
            try:
                reports.append(LinkReport(name, action()))
            except B2BuildError as exc:
                reports.append(LinkReport(name, None, str(exc)))

        apply(f"patch ({self.local.active_patch_symlink})", lambda: self.sync_patch_symlink(self.local.active_patch_symlink))
        for extra in self.config.extra_files:
            enabled = self.local.enabled_extra_symlinks.get(extra.id, False)
            apply(extra.label, lambda e=extra, en=enabled: self.set_file_symlink(self.extra_source(e), e.target_name, en))
        for custom in self.local.custom_symlinks:
            label = str(custom.get("label") or custom.get("target_name") or custom.get("source"))
            apply(
                label,
                lambda c=custom: self.set_file_symlink(
                    Path(str(c["source"])).expanduser(), str(c["target_name"]), bool(c.get("enabled", False))
                ),
            )
        return reports


# --------------------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------------------

def _print_progress(variant: BuildVariant, message: str) -> None:
    print(f"[{variant}] {message}", flush=True)


def cli_main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog=Path(sys.argv[0]).name if sys.argv and sys.argv[0] else "compile.pyw",
        description="Build B2 patch variants (debug, release, dist). Without arguments this file opens the GUI.",
        epilog="--cli is implied by any other option, so 'compile.pyw --variants debug' also runs headless.",
    )
    parser.add_argument("--cli", action="store_true", help="run the command-line builder instead of the GUI")
    parser.add_argument("--variants", nargs="+", choices=VARIANTS, default=list(VARIANTS), help="variants to build")
    parser.add_argument("--refresh-cache", action="store_true", help="re-download the pinned core tag for dist")
    parser.add_argument("--keep-build", action="store_true", help="keep the build/ staging directory after compiling")
    parser.add_argument("--sync-links", action="store_true", help="apply game folder links from .b2local.json after building")
    parser.add_argument("--core", metavar="PATH", help="local core checkout to use (overrides .b2local.json)")
    parser.add_argument(
        "--repo-root", metavar="PATH",
        help=f"patch directory holding {BUILD_CONFIG_NAME} (default: searched upwards from this file, then the working directory)",
    )
    parser.add_argument("-q", "--quiet", action="store_true", help="only print the summary")
    parser.add_argument(
        "--hash", metavar="TEXT", action="append",
        help="print the GSC crc32() (signed 32-bit) and SWITCH_HASH() (23-bit) of TEXT (repeatable) "
        "and exit without building",
    )
    args = parser.parse_args(argv)

    if args.hash is not None:
        for text in args.hash:
            print(f"{text!r}: crc32={gsc_crc32(text)[0]} switch={gsc_switch_hash(text)[0]}")
        return 0

    repo_root = Path(args.repo_root) if args.repo_root else REPO_ROOT
    if repo_root is None:
        print(f"error: {NO_REPO_ROOT_MESSAGE}", file=sys.stderr)
        return 1

    try:
        builder = B2Builder(repo_root, core_override=args.core)
    except B2BuildError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    variants = list(dict.fromkeys(args.variants))
    results = builder.build_all(
        variants,
        refresh_cache=args.refresh_cache,
        keep_build=args.keep_build,
        on_progress=None if args.quiet else _print_progress,
    )

    print("\n=== Summary ===")
    for r in results:
        if r.success:
            rel = r.output_path.relative_to(builder.repo_root) if r.output_path else "?"
            print(f"{r.variant:<8} OK      {rel}  ({r.duration_sec:.2f}s)")
            print(f"{'':<8} crc32:  {r.crc32}")
            print(f"{'':<8} sha256: {r.sha256}")
            print(f"{'':<8} core:   {r.core_source}")
        else:
            print(f"{r.variant:<8} FAILED  ({r.duration_sec:.2f}s)")
            for line in (r.error or "unknown error").splitlines():
                print(f"{'':<8} {line}")
        for warning in r.warnings:
            print(f"{'':<8} warning: {warning}")

    if args.sync_links:
        print("\n=== Links ===")
        for report in builder.links().sync_all():
            if report.error:
                print(f"{report.name}: ERROR {report.error}")
            elif report.status:
                s = report.status
                extra = f" - {s.detail}" if s.detail else ""
                print(f"{report.name}: {s.state} ({s.link_type}) {s.target or ''}{extra}")

    ok = sum(r.success for r in results)
    if ok == len(results):
        return 0
    return 2 if ok else 1


# --------------------------------------------------------------------------------------
# GUI (tkinter is imported lazily by _import_tkinter())
# --------------------------------------------------------------------------------------

# Bound by _import_tkinter(); annotations mentioning them are never evaluated.
tk: Any = None
tkfont: Any = None
ttk: Any = None
filedialog: Any = None
messagebox: Any = None
simpledialog: Any = None


def _import_tkinter() -> None:
    """Import tkinter on first GUI use, so the CLI works on systems without Tk."""
    global tk, tkfont, ttk, filedialog, messagebox, simpledialog
    if tk is not None:
        return
    import tkinter
    import tkinter.filedialog
    import tkinter.font
    import tkinter.messagebox
    import tkinter.simpledialog
    import tkinter.ttk

    tk, tkfont, ttk = tkinter, tkinter.font, tkinter.ttk
    filedialog, messagebox, simpledialog = tkinter.filedialog, tkinter.messagebox, tkinter.simpledialog


VARIANT_TITLES = {"debug": "Debug", "release": "Release", "dist": "Dist"}
PATCH_CHOICE_TITLES = {"none": "Off", "debug": "Debug", "release": "Release", "dist": "Dist"}
ACTIVITY = "activity"

# Dark palette (plain strings, so the CLI never needs tkinter)
BG = "#16181d"  # window and frames
BG_RAISED = "#1f2229"  # tabs, tooltips
BG_LOG = "#101216"  # log panes
FIELD = "#252932"  # entries, comboboxes, checkbox indicators
FIELD_READONLY = "#1c1f26"
BUTTON = "#2d323c"
BUTTON_HOVER = "#3a404c"
BUTTON_PRESSED = "#454c5a"
BORDER = "#3a3f4b"
TROUGH = "#1b1e24"
FG = "#e6e8ee"
FG_DISABLED = "#6b7280"
ACCENT = "#3b82f6"
ACCENT_HOVER = "#2563eb"
ACCENT_PRESSED = "#1d4ed8"
ACCENT_DISABLED = "#26324a"
SELECT_BG = "#2f4a7a"

# Badge palette: kind -> (background, foreground); muted fills with bright text
BADGE_COLORS: dict[str, tuple[str, str]] = {
    "ok": ("#17472b", "#86efac"),
    "failed": ("#5a1d1a", "#fca5a5"),
    "building": ("#5a400c", "#fcd34d"),
    "queued": ("#2b3a55", "#bfdbfe"),
    "idle": ("#2a2e37", "#a0a8b8"),
    "previous": ("#16352a", "#6ee7b7"),
    "linked": ("#17472b", "#86efac"),
    "broken": ("#5a400c", "#fcd34d"),
    "missing": ("#4a3a12", "#fde68a"),
    "conflict": ("#5a1d1a", "#fca5a5"),
    "disabled": ("#2a2e37", "#a0a8b8"),
    "error": ("#5a1d1a", "#fca5a5"),
}
FG_MUTED = "#9aa3b2"
FG_ERROR = "#f87171"
FG_WARN = "#fbbf24"
FG_OK = "#4ade80"
FG_BUSY = "#60a5fa"

_TAG_RE = re.compile(r"[A-Za-z0-9._\-/+]*")
_ERROR_RE = re.compile(r"\[ERROR\]|\bFAILED\b|\berror\b", re.I)


# --------------------------------------------------------------------------------------
# Small helpers
# --------------------------------------------------------------------------------------


def open_in_file_manager(path: Path, select: bool = False) -> None:
    """Open a folder (or reveal a file) in Explorer / Finder / the desktop file manager."""
    if _WIN:
        if select and path.is_file():
            subprocess.Popen(["explorer", "/select,", str(path)])
        else:
            os.startfile(str(path if path.is_dir() else path.parent))  # type: ignore[attr-defined]
        return
    folder = path if path.is_dir() else path.parent
    opener = "open" if sys.platform == "darwin" else "xdg-open"
    subprocess.Popen([opener, str(folder)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def apply_dark_title_bar(window: Any) -> None:
    """Ask Windows 10 (1809+) / 11 for a dark title bar; silently does nothing elsewhere."""
    if not _WIN:
        return
    try:
        import ctypes

        window.update_idletasks()  # make sure the native frame exists
        hwnd = ctypes.windll.user32.GetParent(window.winfo_id()) or window.winfo_id()  # type: ignore[attr-defined]
        value = ctypes.c_int(1)
        for attribute in (20, 19):  # DWMWA_USE_IMMERSIVE_DARK_MODE; 19 on builds before 20H1
            result = ctypes.windll.dwmapi.DwmSetWindowAttribute(  # type: ignore[attr-defined]
                ctypes.c_void_p(hwnd), ctypes.c_uint(attribute), ctypes.byref(value), ctypes.sizeof(value)
            )
            if result == 0:
                break
    except Exception:
        pass


def short_path(text: str, limit: int = 52) -> str:
    return text if len(text) <= limit else "…" + text[-(limit - 1) :]


def display_path(path: Path | str) -> str:
    p = Path(path)
    if REPO_ROOT is None:
        return str(p)
    try:
        return p.resolve().relative_to(REPO_ROOT).as_posix()
    except (ValueError, OSError):
        return str(p)


def link_text(status: Any) -> str:
    if status.link_type != "none" and status.state in ("linked", "broken", "conflict"):
        return f"{status.state} ({status.link_type})"
    return str(status.state)


def link_detail(status: Any) -> str:
    lines = []
    if status.target is not None:
        lines.append(f"Target: {status.target}")
    if status.source is not None:
        lines.append(f"Source: {status.source}")
    if status.detail:
        lines.append(status.detail)
    return "\n".join(lines)


class Tooltip:
    def __init__(self, widget: tk.Widget, text: str = "") -> None:
        self.widget = widget
        self.text = text
        self._tip: tk.Toplevel | None = None
        self._after: str | None = None
        widget.bind("<Enter>", self._schedule, add="+")
        widget.bind("<Leave>", self._hide, add="+")
        widget.bind("<ButtonPress>", self._hide, add="+")

    def _schedule(self, _event: Any = None) -> None:
        self._cancel()
        if self.text:
            self._after = self.widget.after(450, self._show)

    def _cancel(self) -> None:
        if self._after is not None:
            self.widget.after_cancel(self._after)
            self._after = None

    def _show(self) -> None:
        self._after = None
        if not self.text or not self.widget.winfo_exists():
            return
        x = self.widget.winfo_rootx() + 8
        y = self.widget.winfo_rooty() + self.widget.winfo_height() + 4
        self._tip = tw = tk.Toplevel(self.widget)
        tw.wm_overrideredirect(True)
        tw.wm_geometry(f"+{x}+{y}")
        tk.Label(
            tw, text=self.text, justify="left", bg=BG_RAISED, fg=FG, bd=0, padx=7, pady=4, wraplength=560,
            highlightthickness=1, highlightbackground=BORDER, highlightcolor=BORDER,
        ).pack()

    def _hide(self, _event: Any = None) -> None:
        self._cancel()
        if self._tip is not None:
            self._tip.destroy()
            self._tip = None


class Badge:
    """A coloured status pill (wraps a ``tk.Label`` so tkinter can be imported lazily)."""

    def __init__(self, master: tk.Misc, font: tkfont.Font, width: int = 0) -> None:
        self.label = tk.Label(master, font=font, padx=8, pady=1, bd=0, width=width)
        self.grid = self.label.grid
        self.set("idle", "Idle")

    def set(self, kind: str, text: str) -> None:
        bg, fg = BADGE_COLORS.get(kind, BADGE_COLORS["idle"])
        self.label.configure(text=text, bg=bg, fg=fg)


class ScrollFrame:
    """A vertically scrollable frame; put children in ``.inner`` and place ``.frame``."""

    def __init__(self, master: tk.Misc, height: int) -> None:
        self.frame = frame = ttk.Frame(master)
        self.grid = frame.grid
        bg = ttk.Style().lookup("TFrame", "background") or BG
        self.canvas = tk.Canvas(frame, height=height, highlightthickness=0, bd=0, background=bg)
        self.vsb = ttk.Scrollbar(frame, orient="vertical", command=self.canvas.yview)
        self.inner = ttk.Frame(self.canvas)
        self._window = self.canvas.create_window((0, 0), window=self.inner, anchor="nw")
        self.canvas.configure(yscrollcommand=self.vsb.set)
        self.inner.bind("<Configure>", lambda _e: self.canvas.configure(scrollregion=self.canvas.bbox("all")))
        self.canvas.bind("<Configure>", lambda e: self.canvas.itemconfigure(self._window, width=e.width))
        self.canvas.grid(row=0, column=0, sticky="nsew")
        self.vsb.grid(row=0, column=1, sticky="ns")
        frame.columnconfigure(0, weight=1)
        frame.rowconfigure(0, weight=1)
        for seq in ("<MouseWheel>", "<Button-4>", "<Button-5>"):
            frame.bind_all(seq, self._on_wheel, add="+")

    def _on_wheel(self, event: Any) -> None:
        try:
            widget = self.frame.winfo_containing(event.x_root, event.y_root)
        except (KeyError, tk.TclError):
            return
        if widget is None or not str(widget).startswith(str(self.frame)):
            return
        if self.inner.winfo_reqheight() <= self.canvas.winfo_height():
            return
        if event.num == 4:
            step = -1
        elif event.num == 5:
            step = 1
        else:
            step = -1 if event.delta > 0 else 1
        self.canvas.yview_scroll(step, "units")


@dataclass
class LinkRow:
    kind: str  # "extra" | "custom"
    var: tk.BooleanVar
    badge: Badge
    tooltip: Tooltip
    extra: ExtraFile | None = None
    custom: dict[str, Any] | None = None


@dataclass
class VariantCard:
    frame: ttk.Labelframe
    badge: Badge
    duration: ttk.Label
    output_var: tk.StringVar
    crc_var: tk.StringVar
    sha_var: tk.StringVar
    note: ttk.Label
    copy_btn: ttk.Button
    open_btn: ttk.Button


# --------------------------------------------------------------------------------------
# Application
# --------------------------------------------------------------------------------------


class CompileApp:
    def __init__(self, root: tk.Tk, build_cfg: Any, local_cfg: Any, repo_root: Path) -> None:
        self.root = root
        self.repo_root = repo_root
        self.build_cfg = build_cfg
        self.local_cfg = local_cfg

        self.queue: queue.Queue[tuple[Any, ...]] = queue.Queue()
        self.worker: threading.Thread | None = None
        self.results: dict[str, Any] = {}
        self.link_rows: list[LinkRow] = []
        self._pending_logs: dict[str, list[str]] = {}
        self._build_variants: list[str] = []
        self._build_started = 0.0
        self._current_variant: str | None = None

        root.title(f"{build_cfg.patch_name.upper()} Builder")
        root.minsize(960, 720)
        root.geometry("1120x840")
        root.report_callback_exception = self._on_tk_error  # type: ignore[method-assign]
        root.protocol("WM_DELETE_WINDOW", self.on_close)

        self._init_styles()
        self._build_ui()
        self._bind_keys()

        self._load_previous_outputs()
        self._refresh_path_hints()
        self._rebuild_link_rows()
        self.refresh_links()
        self._set_status("Idle", FG_MUTED)
        self.log_activity(f"Repo: {self.repo_root}")
        self.root.after(60, self._poll_queue)
        self.refresh_tags()

    # ---- styles ------------------------------------------------------------------

    def _init_styles(self) -> None:
        style = ttk.Style(self.root)
        if "clam" in style.theme_names():
            style.theme_use("clam")  # the native Windows/macOS themes ignore most colour options
        self._init_dark_palette(style)

        base = tkfont.nametofont("TkDefaultFont")
        family = base.actual("family")
        size = int(base.actual("size")) or 9
        self.font_title = tkfont.Font(family=family, size=size + 6, weight="bold")
        self.font_bold = tkfont.Font(family=family, size=size, weight="bold")
        self.font_small = tkfont.Font(family=family, size=max(size - 1, 7))
        self.font_badge = tkfont.Font(family=family, size=max(size - 1, 7), weight="bold")
        self.font_status = tkfont.Font(family=family, size=size + 2, weight="bold")
        mono = tkfont.nametofont("TkFixedFont").copy()
        if _WIN:
            mono.configure(family="Consolas", size=max(size, 9))
        self.font_mono = mono
        self.font_mono_small = mono.copy()
        self.font_mono_small.configure(size=max(int(mono.actual("size")) - 1, 8))

        style.configure(
            "Compile.TButton", font=(family, size + 2, "bold"), padding=(18, 8), background=ACCENT,
            foreground="#ffffff", bordercolor=ACCENT_PRESSED, lightcolor=ACCENT, darkcolor=ACCENT,
        )
        style.map(
            "Compile.TButton",
            background=[("disabled", ACCENT_DISABLED), ("pressed", ACCENT_PRESSED), ("active", ACCENT_HOVER)],
            foreground=[("disabled", "#8b96aa")],
            lightcolor=[("disabled", ACCENT_DISABLED), ("pressed", ACCENT_PRESSED), ("active", ACCENT_HOVER)],
            darkcolor=[("disabled", ACCENT_DISABLED), ("pressed", ACCENT_PRESSED), ("active", ACCENT_HOVER)],
            bordercolor=[("disabled", BORDER), ("focus", "#93c5fd")],
        )
        style.configure("Muted.TLabel", foreground=FG_MUTED, font=self.font_small)
        style.configure("Title.TLabel", font=self.font_title)
        style.configure("Section.TLabelframe.Label", font=self.font_bold)
        style.configure("Card.TLabelframe.Label", font=self.font_bold)
        style.configure("Small.TButton", padding=(6, 1))

    def _init_dark_palette(self, style: Any) -> None:
        root = self.root
        root.configure(background=BG)
        apply_dark_title_bar(root)
        # Classic Tk widgets (and the combobox popdown listbox) read the option database.
        for pattern, value in (
            ("*TCombobox*Listbox*Background", FIELD),
            ("*TCombobox*Listbox*Foreground", FG),
            ("*TCombobox*Listbox*selectBackground", SELECT_BG),
            ("*TCombobox*Listbox*selectForeground", FG),
            ("*TCombobox*Listbox*borderWidth", 0),
            ("*Toplevel*Background", BG),
            ("*Menu*Background", FIELD),
            ("*Menu*Foreground", FG),
        ):
            root.option_add(pattern, value)

        style.configure(
            ".", background=BG, foreground=FG, fieldbackground=FIELD, bordercolor=BORDER, lightcolor=BG,
            darkcolor=BG, troughcolor=TROUGH, focuscolor=ACCENT, selectbackground=SELECT_BG,
            selectforeground=FG, insertcolor=FG, arrowcolor=FG,
        )
        style.map(".", foreground=[("disabled", FG_DISABLED)])
        style.configure("TFrame", background=BG)
        style.configure("TLabel", background=BG, foreground=FG)
        style.configure("TLabelframe", background=BG, bordercolor=BORDER, lightcolor=BG, darkcolor=BG)
        style.configure("TLabelframe.Label", background=BG, foreground=FG)
        style.configure("TSeparator", background=BORDER)
        style.configure("TPanedwindow", background=BG)
        style.configure("Sash", background=BG, sashthickness=6, gripcount=0, lightcolor=BG, bordercolor=BG)

        style.configure(
            "TButton", background=BUTTON, foreground=FG, bordercolor=BORDER, lightcolor=BUTTON, darkcolor=BUTTON,
            focuscolor=ACCENT,
        )
        style.map(
            "TButton",
            background=[("disabled", FIELD_READONLY), ("pressed", BUTTON_PRESSED), ("active", BUTTON_HOVER)],
            lightcolor=[("disabled", FIELD_READONLY), ("pressed", BUTTON_PRESSED), ("active", BUTTON_HOVER)],
            darkcolor=[("disabled", FIELD_READONLY), ("pressed", BUTTON_PRESSED), ("active", BUTTON_HOVER)],
            foreground=[("disabled", FG_DISABLED)],
            bordercolor=[("focus", ACCENT)],
        )

        for name in ("TCheckbutton", "TRadiobutton"):
            style.configure(
                name, background=BG, foreground=FG, indicatorbackground=FIELD, indicatorforeground="#ffffff",
                upperbordercolor=BORDER, lowerbordercolor=BORDER, focuscolor=BG,
            )
            style.map(
                name,
                background=[("active", BG)],
                foreground=[("disabled", FG_DISABLED)],
                indicatorbackground=[
                    ("disabled", FIELD_READONLY), ("selected", ACCENT), ("pressed", BUTTON_PRESSED),
                    ("active", BUTTON_HOVER),
                ],
                upperbordercolor=[("selected", ACCENT), ("active", "#5b6475")],
                lowerbordercolor=[("selected", ACCENT), ("active", "#5b6475")],
            )

        for name in ("TEntry", "TCombobox"):
            style.configure(
                name, fieldbackground=FIELD, foreground=FG, insertcolor=FG, bordercolor=BORDER, lightcolor=FIELD,
                darkcolor=FIELD, selectbackground=SELECT_BG, selectforeground=FG, padding=(5, 3),
            )
            style.map(
                name,
                fieldbackground=[("readonly", FIELD_READONLY), ("disabled", FIELD_READONLY)],
                foreground=[("disabled", FG_DISABLED)],
                bordercolor=[("focus", ACCENT)],
                lightcolor=[("focus", ACCENT)],
                selectbackground=[("!focus", FIELD)],
                selectforeground=[("!focus", FG)],
            )
        style.configure("TCombobox", background=BUTTON, arrowcolor=FG, arrowsize=13)
        style.map(
            "TCombobox",
            background=[("pressed", BUTTON_PRESSED), ("active", BUTTON_HOVER)],
            fieldbackground=[("readonly", FIELD), ("disabled", FIELD_READONLY)],
            arrowcolor=[("disabled", FG_DISABLED)],
        )

        style.configure("TNotebook", background=BG, bordercolor=BORDER, lightcolor=BG, darkcolor=BG, tabmargins=(2, 4, 2, 0))
        style.configure(
            "TNotebook.Tab", background=BG_RAISED, foreground=FG_MUTED, bordercolor=BORDER, lightcolor=BG_RAISED,
            darkcolor=BG_RAISED, padding=(10, 4), focuscolor=BG_RAISED,
        )
        style.map(
            "TNotebook.Tab",
            background=[("selected", BG_LOG), ("active", BUTTON)],
            foreground=[("selected", FG), ("active", FG)],
            lightcolor=[("selected", BG_LOG)],
            darkcolor=[("selected", BG_LOG)],
            focuscolor=[("selected", BG_LOG)],
            expand=[("selected", (1, 1, 1, 0))],
        )

        style.configure(
            "TScrollbar", background=BUTTON, troughcolor=TROUGH, bordercolor=TROUGH, lightcolor=BUTTON,
            darkcolor=BUTTON, arrowcolor=FG_MUTED, gripcount=0,
        )
        style.map(
            "TScrollbar",
            background=[("pressed", BUTTON_PRESSED), ("active", BUTTON_HOVER)],
            lightcolor=[("pressed", BUTTON_PRESSED), ("active", BUTTON_HOVER)],
            darkcolor=[("pressed", BUTTON_PRESSED), ("active", BUTTON_HOVER)],
            arrowcolor=[("active", FG), ("disabled", FG_DISABLED)],
        )

    # ---- layout ------------------------------------------------------------------

    def _build_ui(self) -> None:
        outer = ttk.Frame(self.root, padding=(14, 10, 14, 12))
        outer.pack(fill="both", expand=True)
        outer.columnconfigure(0, weight=1)
        outer.rowconfigure(2, weight=1)

        self._build_header(outer).grid(row=0, column=0, sticky="ew")
        ttk.Separator(outer).grid(row=1, column=0, sticky="ew", pady=(8, 8))

        panes = ttk.PanedWindow(outer, orient="vertical")
        panes.grid(row=2, column=0, sticky="nsew")

        top = ttk.Frame(panes)
        top.columnconfigure(0, weight=2, uniform="top")
        top.columnconfigure(1, weight=3, uniform="top")
        top.rowconfigure(0, weight=1)
        self._build_settings(top).grid(row=0, column=0, sticky="nsew", padx=(0, 6))
        self._build_links(top).grid(row=0, column=1, sticky="nsew", padx=(6, 0))
        self._build_cards(top).grid(row=1, column=0, columnspan=2, sticky="ew", pady=(10, 0))
        self._build_hash_tool(top).grid(row=2, column=0, columnspan=2, sticky="ew", pady=(6, 0))

        bottom = ttk.Frame(panes)
        bottom.columnconfigure(0, weight=1)
        bottom.rowconfigure(0, weight=1)
        self._build_logs(bottom).grid(row=0, column=0, sticky="nsew", pady=(8, 0))

        panes.add(top, weight=0)
        panes.add(bottom, weight=1)

    def _build_header(self, parent: ttk.Frame) -> ttk.Frame:
        frame = ttk.Frame(parent)
        frame.columnconfigure(1, weight=1)

        title = ttk.Frame(frame)
        title.grid(row=0, column=0, sticky="w")
        ttk.Label(title, text=f"{self.build_cfg.patch_name.upper()} Builder", style="Title.TLabel").pack(anchor="w")
        ttk.Label(title, text=str(self.repo_root), style="Muted.TLabel").pack(anchor="w")

        self.status_label = ttk.Label(frame, text="Idle", font=self.font_status, anchor="e")
        self.status_label.grid(row=0, column=1, sticky="e")

        bar = ttk.Frame(frame)
        bar.grid(row=1, column=0, columnspan=2, sticky="ew", pady=(10, 0))

        self.compile_btn = ttk.Button(bar, style="Compile.TButton", command=self.start_build)
        self.compile_btn.pack(side="left")
        Tooltip(self.compile_btn, "Build the selected variants (F5 / Ctrl+B).\nA failing variant never stops the others.")

        ttk.Label(bar, text="Variants:").pack(side="left", padx=(18, 4))
        self.variant_vars: dict[str, tk.BooleanVar] = {}
        self.variant_checks: list[ttk.Checkbutton] = []
        for variant in VARIANTS:
            var = tk.BooleanVar(value=True)
            var.trace_add("write", lambda *_: self._update_compile_label())
            self.variant_vars[variant] = var
            check = ttk.Checkbutton(bar, text=VARIANT_TITLES[variant], variable=var)
            check.pack(side="left", padx=4)
            self.variant_checks.append(check)

        ttk.Separator(bar, orient="vertical").pack(side="left", fill="y", padx=12, pady=2)
        self.refresh_cache_var = tk.BooleanVar(value=False)
        refresh = ttk.Checkbutton(bar, text="Refresh Dist Cache", variable=self.refresh_cache_var)
        refresh.pack(side="left")
        Tooltip(refresh, "Re-download the pinned core tag for the dist build instead of using .cache/.")

        self.keep_build_var = tk.BooleanVar(value=False)
        keep_build = ttk.Checkbutton(bar, text="Keep Build Dir", variable=self.keep_build_var)
        keep_build.pack(side="left", padx=(10, 0))
        Tooltip(keep_build, "Preserve the build/ staging directory after compiling (still cleared at the start of the next build).")

        ttk.Label(bar, text="F5 / Ctrl+B", style="Muted.TLabel").pack(side="right")
        self._update_compile_label()
        return frame

    def _build_settings(self, parent: ttk.Frame) -> ttk.Labelframe:
        box = ttk.Labelframe(parent, text="Project & Paths", padding=(10, 6, 10, 8), style="Section.TLabelframe")
        box.columnconfigure(1, weight=1)

        # Core tag (b2build.json)
        ttk.Label(box, text="Core tag").grid(row=0, column=0, sticky="w", padx=(0, 8), pady=(2, 0))
        self.tag_var = tk.StringVar(value=self.build_cfg.core.tag)
        self.tag_combo = ttk.Combobox(box, textvariable=self.tag_var, height=14)
        self.tag_combo.grid(row=0, column=1, sticky="ew", pady=(2, 0))
        self.tag_combo.bind("<Return>", lambda _e: self.save_core_tag())
        self.tag_combo.bind("<<ComboboxSelected>>", self._on_tag_selected)
        self.tag_save_btn = ttk.Button(box, text="Save", width=8, command=self.save_core_tag)
        self.tag_save_btn.grid(row=0, column=2, sticky="ew", padx=(6, 0), pady=(2, 0))
        self.tag_refresh_btn = ttk.Button(box, text="Refresh", width=8, command=self.refresh_tags)
        self.tag_refresh_btn.grid(row=0, column=3, sticky="ew", padx=(4, 0), pady=(2, 0))
        Tooltip(self.tag_refresh_btn, "Re-read the tags published on core.repo.")
        self.tag_hint = ttk.Label(box, style="Muted.TLabel", justify="left")
        self.tag_hint.grid(row=1, column=1, columnspan=3, sticky="w", pady=(1, 6))
        self.tag_hint_tip = Tooltip(self.tag_hint)
        def wrap_hint(_event: Any = None) -> None:
            # The hint combines save and tag-list state, so wrap it to the combobox + buttons width.
            right = self.tag_refresh_btn.winfo_x() + self.tag_refresh_btn.winfo_width()
            self.tag_hint.configure(wraplength=max(right - self.tag_combo.winfo_x(), 160))

        for widget in (box, self.tag_combo, self.tag_refresh_btn):
            widget.bind("<Configure>", wrap_hint, add="+")
        self.tag_var.trace_add("write", lambda *_: self._refresh_tag_hint())
        Tooltip(
            self.tag_combo,
            "core.tag in b2build.json: the T6-B2CORE release tag the dist build downloads.\n"
            "Pick a published tag (saves at once) or type one and press Enter / Save.",
        )
        # Tag list state: None = not fetched yet; fetch results arrive through self.queue.
        self._core_tags: list[str] | None = None
        self._tags_source = ""
        self._tags_error = ""
        self._tags_loading = False
        self._update_tag_values()

        # Local core checkout (.b2local.json)
        ttk.Label(box, text="Local core").grid(row=2, column=0, sticky="w", padx=(0, 8))
        self.core_var = tk.StringVar(value=self.local_cfg.core_checkout)
        core_entry = ttk.Entry(box, textvariable=self.core_var)
        core_entry.grid(row=2, column=1, sticky="ew")
        ttk.Button(box, text="Browse…", width=8, command=self.browse_core).grid(row=2, column=2, sticky="ew", padx=(6, 0))
        self.core_hint = ttk.Label(box, style="Muted.TLabel")
        self.core_hint.grid(row=3, column=1, columnspan=3, sticky="w", pady=(1, 6))
        self.core_hint_tip = Tooltip(self.core_hint)
        Tooltip(core_entry, "core_checkout in .b2local.json: your T6-B2CORE clone, used by debug and release.")

        # Game scripts folder (.b2local.json)
        ttk.Label(box, text="Game scripts").grid(row=4, column=0, sticky="w", padx=(0, 8))
        self.scripts_var = tk.StringVar(value=self.local_cfg.game_scripts_dir)
        scripts_entry = ttk.Entry(box, textvariable=self.scripts_var)
        scripts_entry.grid(row=4, column=1, sticky="ew")
        ttk.Button(box, text="Browse…", width=8, command=self.browse_scripts).grid(
            row=4, column=2, sticky="ew", padx=(6, 0)
        )
        self.open_scripts_btn = ttk.Button(box, text="Open", width=6, command=self.open_scripts_dir)
        self.open_scripts_btn.grid(row=4, column=3, sticky="ew", padx=(4, 0))
        self.scripts_hint = ttk.Label(box, style="Muted.TLabel")
        self.scripts_hint.grid(row=5, column=1, columnspan=3, sticky="w", pady=(1, 0))
        Tooltip(scripts_entry, "game_scripts_dir in .b2local.json: the in-game script folder links are created in.")

        for entry in (core_entry, scripts_entry):
            entry.bind("<Return>", lambda _e: self.commit_paths())
            entry.bind("<FocusOut>", lambda _e: self.commit_paths())

        ttk.Label(
            box, text="Paths save automatically (Enter or leaving the field).", style="Muted.TLabel"
        ).grid(row=6, column=0, columnspan=4, sticky="w", pady=(8, 0))
        return box

    def _build_links(self, parent: ttk.Frame) -> ttk.Labelframe:
        box = ttk.Labelframe(parent, text="In-Game Links", padding=(10, 6, 10, 8), style="Section.TLabelframe")
        box.columnconfigure(0, weight=1)
        box.rowconfigure(4, weight=1)

        patch_row = ttk.Frame(box)
        patch_row.grid(row=0, column=0, sticky="ew")
        patch_row.columnconfigure(1, weight=1)
        ttk.Label(patch_row, text=f"Compiled patch ({self.build_cfg.patch_file})", font=self.font_bold).grid(
            row=0, column=0, sticky="w"
        )
        self.patch_badge = Badge(patch_row, self.font_badge)
        self.patch_badge.grid(row=0, column=2, sticky="e")
        self.patch_tooltip = Tooltip(self.patch_badge.label)

        radios = ttk.Frame(box)
        radios.grid(row=1, column=0, sticky="w", pady=(4, 0))
        self.patch_var = tk.StringVar(value=self.local_cfg.active_patch_symlink)
        self.patch_radios: list[ttk.Radiobutton] = []
        for choice in PATCH_LINK_CHOICES:
            rb = ttk.Radiobutton(
                radios, text=PATCH_CHOICE_TITLES[choice], value=choice, variable=self.patch_var,
                command=self.on_patch_choice,
            )
            rb.pack(side="left", padx=(0, 14))
            self.patch_radios.append(rb)
        self.patch_detail = ttk.Label(box, style="Muted.TLabel")
        self.patch_detail.grid(row=2, column=0, sticky="w", pady=(2, 0))

        ttk.Separator(box).grid(row=3, column=0, sticky="new", pady=(8, 0))

        extras = ttk.Frame(box)
        extras.grid(row=4, column=0, sticky="nsew", pady=(6, 0))
        extras.columnconfigure(0, weight=1)
        extras.rowconfigure(1, weight=1)
        head = ttk.Frame(extras)
        head.grid(row=0, column=0, sticky="ew")
        ttk.Label(head, text="Extra / test files", font=self.font_bold).pack(side="left")
        self.sync_btn = ttk.Button(head, text="Sync All Links", style="Small.TButton", command=self.sync_all_links)
        self.sync_btn.pack(side="right")
        Tooltip(self.sync_btn, "Re-apply the patch link and every extra/custom link from .b2local.json.")
        ttk.Button(head, text="+ Add File…", style="Small.TButton", command=self.add_custom_file).pack(
            side="right", padx=(0, 6)
        )
        self.link_list = ScrollFrame(extras, height=96)
        self.link_list.grid(row=1, column=0, sticky="nsew", pady=(4, 0))
        self.link_list.inner.columnconfigure(1, weight=1)
        return box

    def _build_cards(self, parent: ttk.Frame) -> ttk.Frame:
        frame = ttk.Frame(parent)
        self.cards: dict[str, VariantCard] = {}
        for col, variant in enumerate(VARIANTS):
            frame.columnconfigure(col, weight=1, uniform="cards")
            card = ttk.Labelframe(frame, text=VARIANT_TITLES[variant], padding=(10, 4, 10, 8), style="Card.TLabelframe")
            card.grid(row=0, column=col, sticky="nsew", padx=(0 if col == 0 else 5, 0 if col == 2 else 5))
            card.columnconfigure(1, weight=1)

            badge = Badge(card, self.font_badge)
            badge.grid(row=0, column=0, columnspan=2, sticky="w", pady=(0, 4))
            duration = ttk.Label(card, style="Muted.TLabel")
            duration.grid(row=0, column=1, sticky="e", pady=(0, 4))

            vars_: list[tk.StringVar] = []
            for row, name in enumerate(("Output", "CRC32", "SHA256"), start=1):
                ttk.Label(card, text=name, style="Muted.TLabel").grid(row=row, column=0, sticky="w", padx=(0, 6))
                var = tk.StringVar(value="—")
                ttk.Entry(card, textvariable=var, state="readonly", font=self.font_mono_small).grid(
                    row=row, column=1, sticky="ew", pady=1
                )
                vars_.append(var)

            note = ttk.Label(card, style="Muted.TLabel", wraplength=300, justify="left")
            note.grid(row=4, column=0, columnspan=2, sticky="w", pady=(3, 0))

            buttons = ttk.Frame(card)
            buttons.grid(row=5, column=0, columnspan=2, sticky="ew", pady=(5, 0))
            copy_btn = ttk.Button(buttons, text="Copy Hashes", command=lambda v=variant: self.copy_hashes(v))
            copy_btn.pack(side="left")
            open_btn = ttk.Button(buttons, text="Open Output", command=lambda v=variant: self.open_output(v))
            open_btn.pack(side="left", padx=(6, 0))

            self.cards[variant] = VariantCard(card, badge, duration, *vars_, note, copy_btn, open_btn)
            self._card_idle(variant)
        return frame

    def _build_hash_tool(self, parent: ttk.Frame) -> ttk.Labelframe:
        box = ttk.Labelframe(
            parent, text="GSC String CRC-32", labelanchor="w", padding=(10, 4, 8, 4), style="Section.TLabelframe"
        )
        box.columnconfigure(1, weight=1)

        ttk.Label(box, text="Text").grid(row=0, column=0, sticky="w", padx=(0, 8))
        self.hash_input_var = tk.StringVar()
        hash_entry = ttk.Entry(box, textvariable=self.hash_input_var, font=self.font_mono_small)
        hash_entry.grid(row=0, column=1, sticky="ew")
        Tooltip(hash_entry, "Hashed byte-exact as UTF-8, so case matters unless Lowercase is on.")

        self.hash_lower_var = tk.BooleanVar(value=False)
        lower = ttk.Checkbutton(box, text="Lowercase", variable=self.hash_lower_var)
        lower.grid(row=0, column=2, rowspan=2, sticky="w", padx=(8, 12))
        Tooltip(lower, "Hash the lowercased text, matching crc32(tolower(s)) in GSC.")

        # One row per output, keyed by kind: value field, hex label, Copy button.
        self.hash_rows: dict[str, tuple[tk.StringVar, ttk.Label]] = {}
        rows = (
            (
                "crc32",
                "Signed 32-bit CRC-32, for comparisons: if (crc32(s) == K).\n"
                "gsc-tool rejects hex literals above 0x7FFFFFFF, so use the decimal value.",
            ),
            (
                "switch",
                "23-bit hash for switch cases: switch (SWITCH_HASH(s)) { case K: }.\n"
                "SWITCH_HASH(s) is crc32(s) & 0x7FFFFF; OP_Switch rejects ints above 0x7FFFFF.",
            ),
        )
        for row, (kind, tip) in enumerate(rows):
            ttk.Label(box, text=kind, style="Muted.TLabel").grid(row=row, column=3, sticky="w", padx=(0, 6))
            value_var = tk.StringVar()
            value_entry = ttk.Entry(
                box, textvariable=value_var, state="readonly", width=13, font=self.font_mono_small
            )
            value_entry.grid(row=row, column=4, sticky="ew")
            hex_label = ttk.Label(box, style="Muted.TLabel", font=self.font_mono_small, width=11)
            hex_label.grid(row=row, column=5, sticky="w", padx=(6, 8))
            copy_btn = ttk.Button(
                box, text="Copy", style="Small.TButton", command=lambda k=kind: self.copy_gsc_hash(k)
            )
            copy_btn.grid(row=row, column=6, sticky="e")
            Tooltip(value_entry, tip)
            Tooltip(copy_btn, tip)
            self.hash_rows[kind] = (value_var, hex_label)

        for var in (self.hash_input_var, self.hash_lower_var):
            var.trace_add("write", lambda *_: self._update_gsc_hash())
        self._update_gsc_hash()
        return box

    def _update_gsc_hash(self) -> None:
        text = self.hash_input_var.get()
        if self.hash_lower_var.get():
            text = text.lower()
        for kind, func in (("crc32", gsc_crc32), ("switch", gsc_switch_hash)):
            value, hex_text = func(text)
            value_var, hex_label = self.hash_rows[kind]
            value_var.set(str(value))
            hex_label.configure(text=f"0x{hex_text}")

    def copy_gsc_hash(self, kind: str) -> None:
        value = self.hash_rows[kind][0].get()
        self.root.clipboard_clear()
        self.root.clipboard_append(value)
        self._set_status(f"Copied GSC {kind} hash {value}", FG_OK)

    def _build_logs(self, parent: ttk.Frame) -> ttk.Notebook:
        self.notebook = ttk.Notebook(parent)
        self.log_texts: dict[str, tk.Text] = {}
        self.log_tabs: dict[str, ttk.Frame] = {}
        for key, title in [*VARIANT_TITLES.items(), (ACTIVITY, "Activity")]:
            tab = ttk.Frame(self.notebook)
            tab.columnconfigure(0, weight=1)
            tab.rowconfigure(0, weight=1)
            text = tk.Text(
                tab, wrap="none", font=self.font_mono, height=10, undo=False, relief="flat", borderwidth=0,
                padx=8, pady=6, background=BG_LOG, foreground=FG, insertwidth=0, highlightthickness=0,
                selectbackground=SELECT_BG, selectforeground=FG, inactiveselectbackground=SELECT_BG,
            )
            ys = ttk.Scrollbar(tab, orient="vertical", command=text.yview)
            xs = ttk.Scrollbar(tab, orient="horizontal", command=text.xview)
            text.configure(yscrollcommand=ys.set, xscrollcommand=xs.set, state="disabled")
            text.grid(row=0, column=0, sticky="nsew")
            ys.grid(row=0, column=1, sticky="ns")
            xs.grid(row=1, column=0, sticky="ew")
            text.tag_configure("error", foreground=FG_ERROR)
            text.tag_configure("warn", foreground=FG_WARN)
            text.tag_configure("ok", foreground=FG_OK)
            text.tag_configure("head", foreground=FG_MUTED)
            self.notebook.add(tab, text=f"  {title}  ")
            self.log_texts[key] = text
            self.log_tabs[key] = tab
        return self.notebook

    def _bind_keys(self) -> None:
        for seq in ("<F5>", "<Control-b>", "<Control-B>"):
            self.root.bind_all(seq, self._on_compile_key)

    def _on_compile_key(self, _event: Any = None) -> str:
        self.start_build()
        return "break"

    # ---- generic UI helpers ------------------------------------------------------

    def _set_status(self, text: str, color: str = FG_MUTED) -> None:
        self.status_label.configure(text=text, foreground=color)

    def _error(self, title: str, message: str) -> None:
        self.log_activity(f"{title}: {message}", tag="error")
        messagebox.showerror(title, message, parent=self.root)

    def _on_tk_error(self, exc_type: type[BaseException], exc: BaseException, tb: Any) -> None:
        detail = "".join(traceback.format_exception(exc_type, exc, tb))
        self.log_activity(detail.rstrip(), tag="error")
        messagebox.showerror("Unexpected error", f"{exc_type.__name__}: {exc}\n\nDetails are in the Activity tab.")

    def _update_compile_label(self) -> None:
        if not hasattr(self, "compile_btn"):
            return
        chosen = [VARIANT_TITLES[v] for v in VARIANTS if self.variant_vars[v].get()]
        if len(chosen) == len(VARIANTS):
            label = "Compile All (Debug / Release / Dist)"
        elif chosen:
            label = f"Compile {' / '.join(chosen)}"
        else:
            label = "Select a variant to compile"
        self.compile_btn.configure(text=label)
        if not self.is_building:
            self.compile_btn.state(["!disabled"] if chosen else ["disabled"])

    @staticmethod
    def _line_tag(line: str) -> str | None:
        body = re.sub(r"^\[(?:builder|gsc-tool)\]\s+", "", line)
        if body.startswith("OK ") or body.startswith("Wrote "):
            return "ok"
        if "WARNING" in body.upper():
            return "warn"
        if _ERROR_RE.search(body):
            return "error"
        if body.startswith("==="):
            return "head"
        return None

    def _append_log(self, key: str, lines: list[str], tag: str | None = None) -> None:
        text = self.log_texts[key]
        at_bottom = text.yview()[1] >= 0.999
        text.configure(state="normal")
        for line in lines:
            text.insert("end", line + "\n", (tag or self._line_tag(line) or "",))
        text.configure(state="disabled")
        if at_bottom:
            text.see("end")

    def _clear_log(self, key: str) -> None:
        text = self.log_texts[key]
        text.configure(state="normal")
        text.delete("1.0", "end")
        text.configure(state="disabled")

    def log_activity(self, message: str, tag: str | None = None) -> None:
        stamp = time.strftime("%H:%M:%S")
        lines = message.splitlines() or [""]
        self._append_log(ACTIVITY, [f"[{stamp}] {lines[0]}", *(f"           {ln}" for ln in lines[1:])], tag)

    def _set_tab_title(self, key: str, marker: str = "") -> None:
        title = VARIANT_TITLES.get(key, "Activity")
        self.notebook.tab(self.log_tabs[key], text=f"  {title} {marker}  " if marker else f"  {title}  ")

    def _builder(self) -> Any:
        return B2Builder(self.repo_root, self.build_cfg, self.local_cfg)

    def _links(self) -> Any:
        return self._builder().links()

    def _save_local(self) -> bool:
        try:
            self.local_cfg.save(self.repo_root)
        except OSError as exc:
            self._error("Could not save settings", f"Writing {LOCAL_CONFIG_NAME} failed:\n{exc}")
            return False
        return True

    # ---- settings ----------------------------------------------------------------

    def _core_repo_name(self) -> str:
        try:
            return "/".join(self.build_cfg.core.github_slug)
        except B2BuildError:
            return self.build_cfg.core.repo

    def _tag_list_status(self) -> tuple[str, bool]:
        """Short description of the fetched tag list, and whether it is a problem."""
        repo = self._core_repo_name()
        if self._tags_loading:
            return f"Loading tags from {repo}...", False
        if self._tags_error:
            return "Could not list tags, type one manually (hover for details)", True
        if self._core_tags is None:
            return f"core.repo: {repo}", False
        source = self._tags_source.split(" (", 1)[0]
        fallback = " (fallback)" if self._tags_source != source else ""
        if not self._core_tags:
            if source == TAG_SOURCE_LOCAL:
                return f"No tags in the local core checkout{fallback}", True
            return f"No tags published on {repo} yet", True
        count = len(self._core_tags)
        return f"{count} tag{'s' if count != 1 else ''} from {source}{fallback}", False

    def _refresh_tag_hint(self) -> None:
        saved = self.build_cfg.core.tag
        current = self.tag_var.get().strip()
        status, status_problem = self._tag_list_status()
        tip = [f"core.repo: {self.build_cfg.core.repo}"]
        if self._tags_source:
            tip.append(f"Tags from: {self._tags_source}")
        if self._tags_error:
            tip.append(self._tags_error)
        self.tag_hint_tip.text = "\n".join(tip)
        authoritative = self._tags_source in (TAG_SOURCE_GITHUB, TAG_SOURCE_LS_REMOTE) or self._tags_source.startswith(
            TAG_SOURCE_LS_REMOTE
        )
        if current != saved:
            text, color = f"Unsaved (saved: {saved or 'none'}), press Save or Enter · {status}", FG_WARN
            self.tag_save_btn.state(["!disabled"])
        else:
            self.tag_save_btn.state(["disabled"])
            if not saved:
                text, color = f"No tag set, dist will fail · {status}", FG_WARN
            elif self._core_tags is not None and authoritative and saved not in self._core_tags:
                text, color = f"⚠ {saved} is not a published tag · {status}", FG_WARN
            else:
                text, color = status, (FG_WARN if status_problem else FG_MUTED)
        self.tag_hint.configure(text=text, foreground=color)

    def _update_tag_values(self) -> None:
        values = list(self._core_tags or [])
        saved = self.build_cfg.core.tag
        if saved and saved not in values:
            values.insert(0, saved)  # the pinned tag stays selectable even when unpublished or offline
        self.tag_combo.configure(values=values)

    def refresh_tags(self) -> None:
        """List core.repo's tags in a background thread; the result arrives as a ("tags", ...) message."""
        if self._tags_loading:
            return
        self._tags_loading = True
        self._tags_error = ""
        self.tag_refresh_btn.state(["disabled"])
        self._refresh_tag_hint()
        core_cfg = copy.deepcopy(self.build_cfg.core)
        local = self.local_cfg.core_checkout.strip()
        local_core = Path(local).expanduser() if local else None
        put = self.queue.put

        def work() -> None:
            try:
                tags, source = fetch_core_tags(core_cfg, local_core)
                put(("tags", tags, source, ""))
            except Exception as exc:  # never let the thread die silently; the GUI shows the reason
                put(("tags", None, "", str(exc) or type(exc).__name__))

        threading.Thread(target=work, name="core-tags", daemon=True).start()

    def _on_tags(self, tags: list[str] | None, source: str, error: str) -> None:
        self._tags_loading = False
        self.tag_refresh_btn.state(["!disabled"])
        if error:
            self._tags_error = error
            self._tags_source = ""
            self.log_activity(f"Core tags: {error}", tag="warn")
        else:
            self._core_tags, self._tags_source, self._tags_error = tags, source, ""
            self.log_activity(f"Core tags: {len(tags or [])} from {source}")
        self._update_tag_values()
        self._refresh_tag_hint()

    def _on_tag_selected(self, _event: Any = None) -> None:
        self.tag_combo.selection_clear()
        if self.tag_var.get().strip() != self.build_cfg.core.tag:
            self.save_core_tag()
        else:
            self._refresh_tag_hint()

    def _refresh_path_hints(self) -> None:
        self._refresh_tag_hint()
        try:
            core = self._builder().resolve_local_core()
            self.core_hint.configure(text=f"✓ {self.build_cfg.core.entry_file} found", foreground=FG_OK)
            self.core_hint_tip.text = f"Debug and release use {core}"
        except B2BuildError as exc:
            self.core_hint.configure(
                text=f"✗ {self.build_cfg.core.entry_file} not found: debug/release will fail", foreground=FG_ERROR
            )
            self.core_hint_tip.text = str(exc)
        scripts = self.local_cfg.game_scripts_dir.strip()
        if not scripts:
            self.scripts_hint.configure(text="Not set: in-game links are disabled", foreground=FG_WARN)
            self.open_scripts_btn.state(["disabled"])
        elif expand_path(scripts).is_dir():
            self.scripts_hint.configure(text="✓ Folder exists", foreground=FG_OK)
            self.open_scripts_btn.state(["!disabled"])
        else:
            self.scripts_hint.configure(text="✗ Folder does not exist", foreground=FG_ERROR)
            self.open_scripts_btn.state(["disabled"])

    def save_core_tag(self) -> bool:
        tag = self.tag_var.get().strip()
        if not _TAG_RE.fullmatch(tag) or ".." in tag:
            self._error("Invalid core tag", f"{tag!r} contains unsupported characters.")
            return False
        try:
            fresh = BuildConfig.load(self.repo_root)  # pick up edits made outside the GUI
            fresh.core.tag = tag
            fresh.save(self.repo_root)
        except (B2BuildError, OSError) as exc:
            self._error("Could not save core tag", str(exc))
            return False
        structure_changed = [e.id for e in fresh.extra_files] != [e.id for e in self.build_cfg.extra_files]
        repo_changed = fresh.core.repo != self.build_cfg.core.repo
        self.build_cfg = fresh
        self.tag_var.set(tag)
        self._update_tag_values()
        self._refresh_path_hints()
        if repo_changed:
            self.refresh_tags()
        if structure_changed:
            self._rebuild_link_rows()
        self.refresh_links()
        self.log_activity(f"Saved core.tag = {tag or '(empty)'} to {BUILD_CONFIG_NAME}", tag="ok")
        self._set_status(f"Saved core tag {tag or '(empty)'}", FG_OK)
        return True

    def commit_paths(self) -> bool:
        core = self.core_var.get().strip()
        scripts = self.scripts_var.get().strip()
        old_core, old_scripts = self.local_cfg.core_checkout, self.local_cfg.game_scripts_dir
        if core == old_core and scripts == old_scripts:
            return True
        self.local_cfg.core_checkout, self.local_cfg.game_scripts_dir = core, scripts
        if not self._save_local():
            self.local_cfg.core_checkout, self.local_cfg.game_scripts_dir = old_core, old_scripts
            return False
        if core != old_core:
            self.log_activity(f"Local core set to {core or '(none)'}")
        if scripts != old_scripts:
            self.log_activity(
                f"Game scripts folder set to {scripts or '(none)'}. Use Sync All Links to apply enabled links there."
            )
        self._refresh_path_hints()
        self.refresh_links()
        return True

    def browse_core(self) -> None:
        initial = self.core_var.get().strip() or str(self.repo_root.parent)
        chosen = filedialog.askdirectory(
            parent=self.root, title="Select your T6-B2CORE checkout", initialdir=initial, mustexist=True
        )
        if chosen:
            self.core_var.set(str(Path(chosen)))
            self.commit_paths()

    def browse_scripts(self) -> None:
        raw = self.scripts_var.get().strip()
        initial = str(expand_path(raw)) if raw else str(Path.home())
        chosen = filedialog.askdirectory(
            parent=self.root, title="Select the game's scripts folder", initialdir=initial, mustexist=True
        )
        if chosen:
            self.scripts_var.set(str(Path(chosen)))
            self.commit_paths()

    def open_scripts_dir(self) -> None:
        self.commit_paths()
        raw = self.local_cfg.game_scripts_dir.strip()
        folder = expand_path(raw) if raw else None
        if folder is None or not folder.is_dir():
            self._error("Folder not available", "Set an existing Game Scripts Folder first.")
            return
        self._open(folder)

    def _open(self, path: Path, select: bool = False) -> None:
        try:
            open_in_file_manager(path, select=select)
        except OSError as exc:
            self._error("Could not open folder", str(exc))

    # ---- links -------------------------------------------------------------------

    def _rebuild_link_rows(self) -> None:
        for child in self.link_list.inner.winfo_children():
            child.destroy()
        self.link_rows = []
        inner = self.link_list.inner

        entries: list[tuple[str, Any]] = [("extra", e) for e in self.build_cfg.extra_files]
        entries += [("custom", c) for c in self.local_cfg.custom_symlinks]
        if not entries:
            ttk.Label(
                inner, text="No extra files yet. Use “+ Add File…” to link any .gsc into the game.", style="Muted.TLabel"
            ).grid(row=0, column=0, columnspan=4, sticky="w", pady=4)
            return

        for row_idx, (kind, item) in enumerate(entries):
            if kind == "extra":
                label = item.label
                enabled = bool(self.local_cfg.enabled_extra_symlinks.get(item.id, False))
                desc = f"{item.source} → {item.target_name}"
            else:
                target = str(item.get("target_name", "?"))
                label = str(item.get("label") or target)
                enabled = bool(item.get("enabled", False))
                desc = f"{short_path(display_path(str(item.get('source', '?'))), 40)} → {target}"
            var = tk.BooleanVar(value=enabled)
            check = ttk.Checkbutton(inner, text=label, variable=var)
            check.grid(row=row_idx, column=0, sticky="w", pady=2, padx=(0, 10))
            desc_label = ttk.Label(inner, text=desc, style="Muted.TLabel")
            desc_label.grid(row=row_idx, column=1, sticky="w")
            badge = Badge(inner, self.font_badge)
            badge.grid(row=row_idx, column=2, sticky="e", padx=(8, 0))
            row = LinkRow(kind, var, badge, Tooltip(badge.label), extra=item if kind == "extra" else None,
                          custom=item if kind == "custom" else None)
            Tooltip(desc_label, desc if kind == "extra" else f"{item.get('source', '?')} → {item.get('target_name', '?')}")
            check.configure(command=lambda r=row: self.on_toggle_link(r))
            if kind == "custom":
                remove = ttk.Button(inner, text="×", width=3, style="Small.TButton",
                                    command=lambda r=row: self.remove_custom(r))
                remove.grid(row=row_idx, column=3, sticky="e", padx=(6, 0))
                Tooltip(remove, "Remove this custom link (unlinks it first).")
            self.link_rows.append(row)

    def _row_source(self, row: LinkRow, links: Any) -> tuple[Path, str]:
        if row.kind == "extra":
            return links.extra_source(row.extra), row.extra.target_name
        assert row.custom is not None
        return Path(str(row.custom.get("source", ""))).expanduser(), str(row.custom.get("target_name", ""))

    def refresh_links(self) -> None:
        links = self._links()
        self.patch_var.set(self.local_cfg.active_patch_symlink)
        try:
            status = links.patch_status()
            self.patch_badge.set(status.state, link_text(status))
            self.patch_tooltip.text = link_detail(status)
            active = self.local_cfg.active_patch_symlink
            if status.target is None:
                detail = "Set the Game Scripts Folder to enable links."
            elif active != "none" and status.state == "missing":
                detail = f"{active} not built yet: it links after the next successful {active} build."
            else:
                detail = f"→ {short_path(str(status.target), 70)}" + (f"  ({status.detail})" if status.detail else "")
            self.patch_detail.configure(text=detail)
        except (B2BuildError, OSError) as exc:
            self.patch_badge.set("error", "error")
            self.patch_tooltip.text = str(exc)
            self.patch_detail.configure(text=short_path(str(exc), 90))

        for row in self.link_rows:
            if row.kind == "extra":
                row.var.set(bool(self.local_cfg.enabled_extra_symlinks.get(row.extra.id, False)))
            else:
                row.var.set(bool(row.custom.get("enabled", False)))  # type: ignore[union-attr]
            try:
                source, target = self._row_source(row, links)
                status = links.get_symlink_status(source, target)
                row.badge.set(status.state, link_text(status))
                row.tooltip.text = link_detail(status)
            except (B2BuildError, OSError, ValueError) as exc:
                row.badge.set("error", "error")
                row.tooltip.text = str(exc)

    def on_patch_choice(self) -> None:
        choice = self.patch_var.get()
        previous = self.local_cfg.active_patch_symlink
        if choice == previous:
            self.refresh_links()
            return
        links = self._links()
        if choice != "none" and links.scripts_dir is None:
            self.patch_var.set(previous)
            self._error(
                "Game scripts folder not set",
                "Set the Game Scripts Folder before linking the compiled patch into the game.",
            )
            return
        try:
            if choice != "none" and not links.patch_source(choice).is_file():
                # Not built yet: drop the old link so the game doesn't silently run another variant.
                links.sync_patch_symlink("none")
                note = f"Patch link set to {choice}; it will link after the next successful {choice} build."
            else:
                status = links.sync_patch_symlink(choice)
                note = f"Patch link → {choice}: {link_text(status)}"
                if status.state == "conflict":
                    note += f" ({status.detail})"
        except (B2BuildError, OSError) as exc:
            self.patch_var.set(previous)
            self.refresh_links()
            self._error("Patch link failed", str(exc))
            return
        self.local_cfg.active_patch_symlink = choice
        self._save_local()
        self.log_activity(note)
        self.refresh_links()

    def on_toggle_link(self, row: LinkRow) -> None:
        enabled = bool(row.var.get())
        links = self._links()
        try:
            source, target = self._row_source(row, links)
            status = links.set_file_symlink(source, target, enabled)
        except (B2BuildError, OSError, ValueError) as exc:
            row.var.set(not enabled)
            self.refresh_links()
            self._error("Link failed", str(exc))
            return
        if row.kind == "extra":
            self.local_cfg.enabled_extra_symlinks[row.extra.id] = enabled
        else:
            row.custom["enabled"] = enabled  # type: ignore[index]
        self._save_local()
        msg = f"{'Enabled' if enabled else 'Disabled'} {target}: {link_text(status)}"
        if not enabled and status.state == "conflict":
            msg += " (left alone: not created by b2builder)"
        self.log_activity(msg)
        self.refresh_links()

    def add_custom_file(self) -> None:
        source = filedialog.askopenfilename(
            parent=self.root,
            title="Pick a script to link into the game",
            initialdir=str(self.repo_root),
            filetypes=[("GSC scripts", "*.gsc *.gsh"), ("All files", "*.*")],
        )
        if not source:
            return
        source_path = Path(source)
        target = simpledialog.askstring(
            "Target file name",
            f"File name inside the game scripts folder for\n{source_path}:",
            initialvalue=source_path.name,
            parent=self.root,
        )
        if target is None:
            return
        target = target.strip()
        taken = {self.build_cfg.patch_file.lower()}
        taken |= {e.target_name.lower() for e in self.build_cfg.extra_files}
        taken |= {str(c.get("target_name", "")).lower() for c in self.local_cfg.custom_symlinks}
        if not target or Path(target).name != target:
            self._error("Invalid file name", "Use a plain file name such as my_test.gsc (no folders).")
            return
        if target.lower() in taken:
            self._error("Name already used", f"{target} is already used by another link.")
            return
        entry = {"label": source_path.name, "source": str(source_path), "target_name": target, "enabled": False}
        self.local_cfg.custom_symlinks.append(entry)
        if not self._save_local():
            self.local_cfg.custom_symlinks.remove(entry)
            return
        self.log_activity(f"Added custom link {source_path} → {target}")
        self._rebuild_link_rows()
        row = next(r for r in self.link_rows if r.custom is entry)
        if self._links().scripts_dir is not None:
            row.var.set(True)
            self.on_toggle_link(row)  # link right away; reverts to off on failure
        else:
            self.refresh_links()

    def remove_custom(self, row: LinkRow) -> None:
        entry = row.custom
        assert entry is not None
        target = str(entry.get("target_name", "?"))
        if not messagebox.askyesno(
            "Remove custom link", f"Remove {target} from the list?\nIts link in the game folder is removed too.",
            parent=self.root,
        ):
            return
        links = self._links()
        try:
            source, target = self._row_source(row, links)
            status = links.set_file_symlink(source, target, False)
            if status.state == "conflict":
                self.log_activity(f"{target}: left the file in place (not created by b2builder)", tag="warn")
        except (B2BuildError, OSError, ValueError) as exc:
            self.log_activity(f"Could not unlink {target}: {exc}", tag="warn")
        self.local_cfg.custom_symlinks = [c for c in self.local_cfg.custom_symlinks if c is not entry]
        self._save_local()
        self.log_activity(f"Removed custom link {target}")
        self._rebuild_link_rows()
        self.refresh_links()

    def sync_all_links(self) -> None:
        self.commit_paths()
        links = self._links()
        if links.scripts_dir is None:
            self._error("Game scripts folder not set", "Set the Game Scripts Folder before syncing links.")
            return
        try:
            reports = links.sync_all()
        except (B2BuildError, OSError) as exc:
            self.refresh_links()
            self._error("Sync failed", str(exc))
            return
        errors = []
        for report in reports:
            if report.error:
                errors.append(f"• {report.name}: {report.error}")
                self.log_activity(f"Sync {report.name}: ERROR {report.error}", tag="error")
            elif report.status is not None:
                self.log_activity(f"Sync {report.name}: {link_text(report.status)}")
        self.refresh_links()
        if errors:
            messagebox.showerror("Some links failed", "\n\n".join(errors), parent=self.root)
            self._set_status(f"Links synced with {len(errors)} error(s)", FG_ERROR)
        else:
            self._set_status("All links synced", FG_OK)

    # ---- result cards ------------------------------------------------------------

    def _card_idle(self, variant: str) -> None:
        card = self.cards[variant]
        card.badge.set("idle", "Idle")
        card.duration.configure(text="")
        for var in (card.output_var, card.crc_var, card.sha_var):
            var.set("—")
        card.note.configure(text="Not built in this session", foreground=FG_MUTED)
        card.copy_btn.state(["disabled"])
        card.open_btn.state(["disabled"])

    def _load_previous_outputs(self) -> None:
        builder = self._builder()
        for variant in VARIANTS:
            path = builder.output_path(variant)
            if not path.is_file():
                continue
            try:
                crc, sha = file_hashes(path)
            except OSError:
                continue
            card = self.cards[variant]
            card.badge.set("previous", "Previous build")
            card.duration.configure(text=time.strftime("%Y-%m-%d %H:%M", time.localtime(path.stat().st_mtime)))
            card.output_var.set(display_path(path))
            card.crc_var.set(crc)
            card.sha_var.set(sha)
            card.note.configure(text="Output from an earlier build", foreground=FG_MUTED)
            card.copy_btn.state(["!disabled"])
            card.open_btn.state(["!disabled"])

    def _card_result(self, result: Any) -> None:
        card = self.cards[result.variant]
        card.duration.configure(text=f"{result.duration_sec:.2f} s")
        if result.success:
            card.badge.set("ok", "OK")
            card.output_var.set(display_path(result.output_path) if result.output_path else "—")
            card.crc_var.set(result.crc32 or "—")
            card.sha_var.set(result.sha256 or "—")
            if result.warnings:
                card.note.configure(text=f"⚠ {len(result.warnings)} warning(s), see log", foreground=FG_WARN)
            else:
                card.note.configure(text=f"core: {short_path(result.core_source, 60)}", foreground=FG_MUTED)
            card.copy_btn.state(["!disabled"])
            card.open_btn.state(["!disabled"])
        else:
            card.badge.set("failed", "FAILED")
            for var in (card.output_var, card.crc_var, card.sha_var):
                var.set("—")
            first = (result.error or "unknown error").strip().splitlines()[0]
            card.note.configure(text=short_path(first, 160), foreground=FG_ERROR)
            card.copy_btn.state(["disabled"])
            card.open_btn.state(["!disabled"] if self._builder().output_path(result.variant).parent.is_dir() else ["disabled"])

    def copy_hashes(self, variant: str) -> None:
        card = self.cards[variant]
        crc, sha = card.crc_var.get(), card.sha_var.get()
        if crc in ("", "—"):
            return
        text = f"{self.build_cfg.patch_file} ({variant})\nCRC32: {crc}\nSHA256: {sha}\n"
        self.root.clipboard_clear()
        self.root.clipboard_append(text)
        self.root.update_idletasks()
        self._set_status(f"Copied {VARIANT_TITLES[variant]} hashes", FG_OK)

    def open_output(self, variant: str) -> None:
        path = self._builder().output_path(variant)
        if path.is_file():
            self._open(path, select=True)
        elif path.parent.is_dir():
            self._open(path.parent)
        else:
            self._error("No output", f"{display_path(path)} does not exist yet.")

    # ---- building ----------------------------------------------------------------

    @property
    def is_building(self) -> bool:
        return self.worker is not None and self.worker.is_alive()

    def start_build(self) -> None:
        if self.is_building:
            return
        variants = [v for v in VARIANTS if self.variant_vars[v].get()]
        if not variants:
            self._error("Nothing to build", "Select at least one variant.")
            return
        if not self.commit_paths():
            return
        if self.tag_var.get().strip() != self.build_cfg.core.tag:
            answer = messagebox.askyesnocancel(
                "Unsaved core tag",
                f"Save core tag {self.tag_var.get().strip()!r} to {BUILD_CONFIG_NAME} before building?\n\n"
                "No builds with the saved tag.",
                parent=self.root,
            )
            if answer is None or (answer and not self.save_core_tag()):
                return
        try:
            # The worker gets its own copies so UI edits during the build cannot race with it.
            builder = B2Builder(self.repo_root, copy.deepcopy(self.build_cfg), copy.deepcopy(self.local_cfg))
        except (B2BuildError, OSError) as exc:
            self._error("Cannot start build", str(exc))
            return

        self._build_variants = variants
        self._build_started = time.perf_counter()
        self._current_variant = None
        self._pending_logs = {}
        for variant in variants:
            self.results.pop(variant, None)
            self._clear_log(variant)
            self._set_tab_title(variant, "…")
            card = self.cards[variant]
            card.badge.set("queued", "Queued")
            card.duration.configure(text="")
            card.note.configure(text="Waiting…", foreground=FG_MUTED)
        refresh = bool(self.refresh_cache_var.get())
        keep_build = bool(self.keep_build_var.get())
        notes = []
        if refresh:
            notes.append("refreshing dist cache")
        if keep_build:
            notes.append("keeping build/")
        suffix = f" ({', '.join(notes)})" if notes else ""
        self.log_activity(f"Build started: {', '.join(variants)}{suffix}")
        self._set_building(True)
        self._set_status(f"Starting build ({len(variants)} variant{'s' if len(variants) > 1 else ''})…", FG_BUSY)

        self.worker = threading.Thread(
            target=self._worker, args=(builder, variants, refresh, keep_build), daemon=True
        )
        self.worker.start()

    def _worker(self, builder: Any, variants: list[str], refresh: bool, keep_build: bool) -> None:
        put = self.queue.put
        try:
            results = builder.build_all(
                variants,
                refresh_cache=refresh,
                keep_build=keep_build,
                on_progress=lambda variant, line: put(("log", variant, line)),
                on_result=lambda result: put(("result", result)),
            )
            put(("done", results))
        except BaseException:  # build_variant never raises; this is a last resort
            put(("crash", traceback.format_exc()))

    def _set_building(self, building: bool) -> None:
        widgets = [self.compile_btn, *self.variant_checks, *self.patch_radios, self.sync_btn]
        for widget in widgets:
            widget.state(["disabled"] if building else ["!disabled"])
        if not building:
            self._update_compile_label()
        self.root.configure(cursor="watch" if building else "")

    def _poll_queue(self) -> None:
        """Drain worker messages on the Tk thread; runs for the whole app lifetime."""
        try:
            self._drain_queue()
        finally:
            try:
                self.root.after(60, self._poll_queue)
            except tk.TclError:  # window already destroyed
                pass

    def _drain_queue(self) -> None:
        try:
            for _ in range(2000):
                message = self.queue.get_nowait()
                kind = message[0]
                if kind == "tags":
                    self._on_tags(*message[1:])
                elif kind == "log":
                    _, variant, line = message
                    if variant != self._current_variant:
                        self._flush_logs()
                        self._begin_variant(variant)
                    self._pending_logs.setdefault(variant, []).append(line)
                elif kind == "result":
                    self._flush_logs()
                    self._on_result(message[1])
                elif kind == "done":
                    self._flush_logs()
                    self._on_done(message[1])
                elif kind == "crash":
                    self._flush_logs()
                    self._on_crash(message[1])
        except queue.Empty:
            pass
        self._flush_logs()

    def _flush_logs(self) -> None:
        for variant, lines in self._pending_logs.items():
            if lines:
                self._append_log(variant, lines)
        self._pending_logs = {}

    def _begin_variant(self, variant: str) -> None:
        self._current_variant = variant
        index = self._build_variants.index(variant) + 1 if variant in self._build_variants else 0
        self.cards[variant].badge.set("building", "Building…")
        self.cards[variant].note.configure(text="Compiling…", foreground=FG_BUSY)
        self._append_log(variant, [f"=== {variant} build started {time.strftime('%H:%M:%S')} ==="])
        self.notebook.select(self.log_tabs[variant])
        self._set_status(f"Building {variant}... ({index}/{len(self._build_variants)})", FG_BUSY)

    def _on_result(self, result: Any) -> None:
        self.results[result.variant] = result
        if result.variant != self._current_variant:  # variant failed before logging anything
            self._begin_variant(result.variant)
        self._card_result(result)
        if not result.success:
            self._set_tab_title(result.variant, "✗")
        elif result.warnings:
            self._set_tab_title(result.variant, "⚠")
        else:
            self._set_tab_title(result.variant, "✓")
        state = "OK" if result.success else "FAILED"
        self.log_activity(
            f"{result.variant}: {state} in {result.duration_sec:.2f}s", tag="ok" if result.success else "error"
        )

    def _on_done(self, results: list[Any]) -> None:
        ok = sum(1 for r in results if r.success)
        total = len(results)
        elapsed = time.perf_counter() - self._build_started
        self.worker = None  # the thread may still be unwinding; the build itself is over
        self._set_building(False)
        color = FG_OK if ok == total else (FG_WARN if ok else FG_ERROR)
        self._set_status(f"Done: {ok}/{total} succeeded ({elapsed:.1f} s)", color)
        self.log_activity(f"Build finished: {ok}/{total} succeeded", tag="ok" if ok == total else "warn")
        failed = next((r for r in results if not r.success), None)
        warned = next((r for r in results if r.warnings), None)
        focus = failed or warned
        if focus is not None:
            self.notebook.select(self.log_tabs[focus.variant])
        self._refresh_path_hints()
        self.refresh_links()

    def _on_crash(self, details: str) -> None:
        self.worker = None
        self._set_building(False)
        for variant in self._build_variants:
            if variant not in self.results:
                self.cards[variant].badge.set("failed", "FAILED")
                self._set_tab_title(variant, "✗")
        self._set_status("Build crashed", FG_ERROR)
        self.refresh_links()
        self._error("Build crashed", details.strip().splitlines()[-1] + "\n\nFull traceback is in the Activity tab.")
        self.log_activity(details.rstrip(), tag="error")

    def on_close(self) -> None:
        if self.is_building and not messagebox.askyesno(
            "Build running", "A build is still running. Quit anyway?", parent=self.root
        ):
            return
        try:
            self.commit_paths()
        finally:
            self.root.destroy()


# --------------------------------------------------------------------------------------
# GUI startup
# --------------------------------------------------------------------------------------


def _enable_dpi_awareness() -> None:
    if not _WIN:
        return
    try:
        import ctypes

        ctypes.windll.shcore.SetProcessDpiAwareness(1)  # type: ignore[attr-defined]
    except Exception:
        pass


def load_configs(root: tk.Tk, repo_root: Path) -> tuple[Any, Any] | None:
    """Load both config files, explaining problems in dialogs. ``None`` means quit."""
    try:
        build_cfg = BuildConfig.load(repo_root)
    except Exception as exc:  # ConfigError, but also malformed shapes (KeyError, AttributeError)
        messagebox.showerror(
            "Cannot load project config",
            f"{BUILD_CONFIG_NAME} could not be loaded:\n\n{exc}\n\nFix the file (it is tracked in git) and start again.",
            parent=root,
        )
        return None
    try:
        local_cfg = LocalConfig.load(repo_root)
    except Exception as exc:
        keep_going = messagebox.askyesno(
            "Invalid local settings",
            f"{LOCAL_CONFIG_NAME} could not be loaded:\n\n{exc}\n\n"
            "Continue with default local settings? The file is only overwritten once you change a setting.",
            parent=root,
        )
        if not keep_going:
            return None
        local_cfg = LocalConfig()
    return build_cfg, local_cfg


def gui_main() -> int:
    try:
        _import_tkinter()
    except ImportError as exc:
        if sys.stderr is not None:
            print(
                f"error: the GUI needs tkinter ({exc}). Install it (e.g. python3-tk) or run with --cli.",
                file=sys.stderr,
            )
        return 1
    _enable_dpi_awareness()
    root = tk.Tk()
    root.withdraw()
    if sys.version_info < (3, 11):
        messagebox.showerror("Python too old", "compile.pyw needs Python 3.11 or newer.", parent=root)
        root.destroy()
        return 1
    if REPO_ROOT is None:
        messagebox.showerror("No patch found", NO_REPO_ROOT_MESSAGE, parent=root)
        root.destroy()
        return 1
    configs = load_configs(root, REPO_ROOT)
    if configs is None:
        root.destroy()
        return 1
    try:
        CompileApp(root, *configs, repo_root=REPO_ROOT)
    except Exception:
        messagebox.showerror("Could not start", traceback.format_exc(), parent=root)
        root.destroy()
        return 1
    root.deiconify()
    root.mainloop()
    return 0


# --------------------------------------------------------------------------------------
# Entry point
# --------------------------------------------------------------------------------------


def main(argv: Sequence[str] | None = None) -> int:
    """Dispatch between the GUI and the CLI.

    No arguments (double-click, ``python compile.pyw``) open the GUI. ``--cli`` or any
    other argument runs the CLI with ``--cli`` stripped; unknown arguments go to the CLI
    too, so argparse reports them instead of a GUI silently ignoring them.
    """
    args = list(sys.argv[1:] if argv is None else argv)
    if not args:
        return gui_main()
    if sys.version_info < (3, 11):
        print("error: compile.pyw needs Python 3.11 or newer.", file=sys.stderr)
        return 1
    return cli_main([a for a in args if a != "--cli"])


if __name__ == "__main__":
    sys.exit(main())
