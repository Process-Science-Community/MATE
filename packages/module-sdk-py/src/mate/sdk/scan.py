"""Static security scan of a module folder. Reads files, never imports or runs them.

Two severities:

- ``block``: no legitimate module needs it (compiled binaries, a hidden payload that is
  decoded and executed, credentials in the source, platform internals). An upload or a
  pull request with one is refused.
- ``review``: legitimate but worth a human look (starts processes, opens network
  connections, reads the environment, evaluates code). Reported, never fatal.

This is a reading aid, not a security boundary: a determined author can hide anything from
a static scan. What contains an uploaded module is the sandbox it runs in.
"""

from __future__ import annotations

import ast
import re
import subprocess
import warnings
from collections.abc import Collection, Iterator
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Literal

from mate.sdk.errors import ModuleManifestError
from mate.sdk.manifest import Manifest

Severity = Literal["block", "review"]

# Build artefacts the platform creates itself; an archive never ships them.
SKIP_DIRS = frozenset({".venv", ".deps", ".dist", "node_modules", "__pycache__", ".git"})
MAX_TEXT_BYTES = 2 * 1024 * 1024

_EXECUTABLE_MAGIC = {
    b"\x7fELF": "ELF",
    b"MZ": "Windows",
    b"\xfe\xed\xfa\xce": "Mach-O",
    b"\xfe\xed\xfa\xcf": "Mach-O",
    b"\xce\xfa\xed\xfe": "Mach-O",
    b"\xcf\xfa\xed\xfe": "Mach-O",
}
_COMPILED_SUFFIXES = {".so", ".dylib", ".dll", ".exe", ".pyc", ".pyd", ".pyo", ".pth", ".whl"}
_PICKLE_SUFFIXES = {".pkl", ".pickle", ".joblib", ".pt", ".pth"}

_SECRETS = {
    "private key": re.compile(r"-----BEGIN (?:[A-Z]+ )*PRIVATE KEY-----"),
    "AWS access key": re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    "GitHub token": re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{36}|github_pat_[A-Za-z0-9_]{40,})"),
    "API key": re.compile(r"\bsk-(?:ant-|proj-)?[A-Za-z0-9_-]{32,}"),
}

_NETWORK = frozenset(
    [
        "socket",
        "ssl",
        "http",
        "urllib",
        "requests",
        "httpx",
        "aiohttp",
        "ftplib",
        "smtplib",
        "websocket",
        "websockets",
        "paramiko",
        "telnetlib",
        "xmlrpc",
    ]
)
_NATIVE = {"ctypes", "cffi"}
_UNSAFE_LOAD = {"pickle", "marshal", "shelve", "dill", "cloudpickle", "joblib"}
_PROCESS = {"subprocess", "pty"}
_IMPORT_NOTES = (
    (_NETWORK, "opens network connections"),
    (_NATIVE, "calls native code"),
    (_UNSAFE_LOAD, "loads serialized objects, which can execute code"),
    (_PROCESS, "starts processes"),
)
_PROCESS_CALL = re.compile(
    r"os\.(?:system|popen|exec\w*|spawn\w*|fork\w*|posix_spawn\w*)"
    r"|asyncio\.(?:subprocess\.)?create_subprocess_(?:exec|shell)"
)
_EVALUATORS = {"eval", "exec", "compile"}
_ENVIRONMENT = {"os.environ", "os.environb", "os.getenv", "os.getenvb"}
_DECODERS = frozenset(
    [
        "b64decode",
        "b32decode",
        "b16decode",
        "a85decode",
        "b85decode",
        "unhexlify",
        "fromhex",
        "decompress",
        "loads",
    ]
)

_FRONTEND = {
    "evaluates code": re.compile(r"\beval\s*\(|\bnew\s+Function\s*\("),
    "writes raw HTML": re.compile(r"dangerouslySetInnerHTML|\.innerHTML\s*="),
    "reads browser storage or cookies": re.compile(
        r"document\.cookie|\b(?:local|session)Storage\b"
    ),
    "talks to another server": re.compile(
        r"""(?:fetch|EventSource|WebSocket|sendBeacon)\s*\(\s*["'`](?:https?|wss?):"""
    ),
}


@dataclass(frozen=True)
class Finding:
    severity: Severity
    rule: str
    message: str
    file: str = ""
    line: int = 0

    def as_dict(self) -> dict[str, str | int]:
        return asdict(self)

    def __str__(self) -> str:
        where = f"{self.file}:{self.line}: " if self.line else f"{self.file}: " if self.file else ""
        return f"{self.severity.upper():6} {where}{self.message} [{self.rule}]"


def scan_module(folder: Path, only: Collection[Path] | None = None) -> list[Finding]:
    """Every finding for the module in *folder*, blocking ones first. *only* names the
    files to scan (a checkout holds ignored build output that never ships); they are read
    even inside ``SKIP_DIRS``, because a committed file ships wherever it lies."""
    if only is None:
        files = module_files(folder)
    else:  # git still lists a file that was deleted but not committed
        files = (p for p in sorted(only) if p.is_symlink() or p.is_file())
    findings = [f for path in files for f in _scan_file(folder, path)]
    findings += _scan_manifest(folder)
    return sorted(findings, key=lambda f: (f.severity != "block", f.file, f.line, f.rule))


def versioned_files(folder: Path) -> set[Path] | None:
    """The files git would commit from *folder* (ignored ones left out), or ``None`` when
    git knows none: outside a repository, or the whole folder is ignored."""
    try:
        out = subprocess.run(
            ["git", "ls-files", "-z", "--cached", "--others", "--exclude-standard"],
            cwd=folder,
            capture_output=True,
            check=True,
        ).stdout
    except (OSError, subprocess.CalledProcessError):
        return None
    return {folder / name for name in out.decode().split("\0") if name} or None


def module_files(folder: Path) -> Iterator[Path]:
    for path in sorted(folder.iterdir()):
        if path.is_symlink():
            yield path
        elif path.is_dir():
            if path.name not in SKIP_DIRS:
                yield from module_files(path)
        else:
            yield path


def _scan_file(root: Path, path: Path) -> list[Finding]:
    rel = path.relative_to(root).as_posix()
    if path.is_symlink():
        return [Finding("block", "symlink", "is a symbolic link", rel)]
    suffix = path.suffix.lower()
    with path.open("rb") as fh:
        head = fh.read(8)
    kind = next((k for magic, k in _EXECUTABLE_MAGIC.items() if head.startswith(magic)), None)
    if kind or suffix in _COMPILED_SUFFIXES:
        return [Finding("block", "binary", f"is a compiled {kind or suffix} file", rel)]
    if suffix in {".jar", ".class"}:
        return [Finding("review", "jar", "is compiled Java, its source cannot be read here", rel)]
    if suffix in _PICKLE_SUFFIXES:
        return [Finding("review", "pickle", "is a pickle; loading it can execute code", rel)]
    if path.stat().st_size > MAX_TEXT_BYTES:
        return [Finding("review", "large-file", "is over 2 MB and was not read", rel)]
    text = path.read_text(encoding="utf-8", errors="replace")
    out = [
        Finding("block", "secret", f"contains a {name}", rel, _line(text, m.start()))
        for name, pattern in _SECRETS.items()
        if (m := pattern.search(text))
    ]
    if suffix == ".py":
        out += _scan_python(rel, text)
    elif suffix in {".ts", ".tsx", ".js", ".jsx", ".mjs"}:
        out += [
            Finding("review", "frontend", note, rel, _line(text, m.start()))
            for note, pattern in _FRONTEND.items()
            if (m := pattern.search(text))
        ]
    return out


def _line(text: str, offset: int) -> int:
    return text.count("\n", 0, offset) + 1


def _scan_python(rel: str, text: str) -> list[Finding]:
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")  # SyntaxWarnings are the author's linter's job
            tree = ast.parse(text)
    except (SyntaxError, ValueError) as exc:
        line = getattr(exc, "lineno", None) or 0
        return [Finding("block", "syntax", f"is not valid Python: {exc}", rel, line)]
    in_tests = rel.startswith("tests/")
    aliases = _aliases(tree)
    out: list[Finding] = []
    for node in ast.walk(tree):
        line = getattr(node, "lineno", 0)
        if isinstance(node, ast.Import | ast.ImportFrom):
            out += [f for name in _imported(node) for f in _import_findings(rel, line, name)]
        elif isinstance(node, ast.Call):
            name = _dotted(node.func, aliases).removeprefix("builtins.")
            # An import elsewhere in the file may only seem to rename the builtin.
            if name in _EVALUATORS or _dotted(node.func, {}) in _EVALUATORS:
                if any(_decodes(arg) for arg in node.args):
                    message = "decodes data and executes it"
                    out.append(Finding("block", "hidden-code", message, rel, line))
                else:
                    out.append(Finding("review", "eval", f"calls {name}()", rel, line))
            elif name in {"__import__", "importlib.import_module"}:
                target = node.args[0] if node.args else None
                if isinstance(target, ast.Constant) and isinstance(target.value, str):
                    out += _import_findings(rel, line, target.value)
                else:
                    message = "imports a module whose name is computed at runtime"
                    out.append(Finding("review", "dynamic-import", message, rel, line))
            elif _PROCESS_CALL.fullmatch(name):
                out.append(Finding("review", "process", f"calls {name}()", rel, line))
        elif isinstance(node, ast.Attribute | ast.Name) and _dotted(node, aliases) in _ENVIRONMENT:
            out.append(Finding("review", "environment", "reads the environment", rel, line))
    if in_tests:  # tests never run on the platform; only hidden payloads matter there
        out = [f for f in out if f.rule == "hidden-code"]
    # One line per rule and file is enough to know where to look.
    return list({(f.rule, f.message): f for f in reversed(out)}.values())


def _imported(node: ast.Import | ast.ImportFrom) -> list[str]:
    if isinstance(node, ast.Import):
        return [alias.name for alias in node.names]
    if node.level or not node.module:
        return []
    return [node.module, *(f"{node.module}.{alias.name}" for alias in node.names)]


def _import_findings(rel: str, line: int, name: str) -> list[Finding]:
    if name == "mate.api" or name.startswith("mate.api."):
        message = "imports the platform's internals; use mate.sdk"
        return [Finding("block", "platform-internals", message, rel, line)]
    top = name.split(".")[0]
    return [
        Finding("review", "import", f"imports {top}: {note}", rel, line)
        for names, note in _IMPORT_NOTES
        if top in names
    ]


def _aliases(tree: ast.Module) -> dict[str, str]:
    """Local name -> what it was imported as: ``from os import system as s`` gives
    ``{"s": "os.system"}``."""
    found: dict[str, str] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            found |= {a.asname: a.name for a in node.names if a.asname}
        elif isinstance(node, ast.ImportFrom) and node.module and not node.level:
            found |= {a.asname or a.name: f"{node.module}.{a.name}" for a in node.names}
    return found


def _dotted(node: ast.expr, aliases: dict[str, str]) -> str:
    parts: list[str] = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    if not isinstance(node, ast.Name):
        return ""
    return ".".join([aliases.get(node.id, node.id), *reversed(parts)])


def _decodes(node: ast.expr) -> bool:
    """Whether an expression decodes or decompresses data somewhere inside."""
    return any(
        isinstance(n, ast.Call)
        and (n.func.attr if isinstance(n.func, ast.Attribute) else _dotted(n.func, {})) in _DECODERS
        for n in ast.walk(node)
    )


def _scan_manifest(folder: Path) -> list[Finding]:
    try:
        manifest = Manifest.load_yaml(folder / "manifest.yaml")
    except (ModuleManifestError, OSError) as exc:
        return [Finding("block", "manifest", f"cannot be read: {exc}", "manifest.yaml")]
    out: list[Finding] = []
    for spec in manifest.dependencies.python.packages:
        if spec.lstrip().startswith("-"):
            message = f"dependency {spec!r} is an installer option, not a package"
            out.append(Finding("block", "dependency", message, "manifest.yaml"))
        elif "://" in spec or "@" in spec or "/" in spec:
            message = f"dependency {spec!r} does not come from the package index"
            out.append(Finding("review", "dependency", message, "manifest.yaml"))
        elif not re.search(r"[=<>~]", spec):
            message = f"dependency {spec!r} has no version limit"
            out.append(Finding("review", "dependency", message, "manifest.yaml"))
    if manifest.dependencies.npm:
        message = f"installs npm packages: {', '.join(manifest.dependencies.npm)}"
        out.append(Finding("review", "dependency", message, "manifest.yaml"))
    if (folder / "pyproject.toml").is_file():
        message = "ships its own build configuration, which runs during installation"
        out.append(Finding("review", "dependency", message, "pyproject.toml"))
    return out
