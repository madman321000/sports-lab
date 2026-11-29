"""Policy: what the agent may read, write, and run inside one workspace.

Every check returns a `Decision`. Checks run in two stages:

1. Hard rules, whatever the mode, never sent to the approval callback:
   - paths must be relative and resolve (following symlinks) inside the workspace;
   - writes to protected paths (the list in scripts/check_protected.py) and to `.git`
     are denied, compared case-insensitively;
   - `.env*` files, key files, `$SPORTS_LAB_PRIVATE_DIR`, and configured holdout
     paths can be neither read nor written;
   - `--no-verify` (and its abbreviations), `gh`, network tools, shells, and the
     listed command wrappers are never run, and neither are git's network and
     config subcommands (`push`, `fetch`, `config`, ...), its options that change
     config, directories, or executables (`-c`, `-C`, `--git-dir`, ...), or
     `commit`, `merge`, or `am` with `-n`. None of these may be allowlisted.
2. The approval mode:
   - `DENY`: allowlisted actions run; everything else is denied. Nobody is asked.
   - `ALLOWLIST`: allowlisted actions run without asking; anything else goes to the
     `ask` callback.
   - `ASK`: every action goes to the `ask` callback.
   The callback is `ask(kind, subject) -> bool`, with kind "read", "write", or
   "command". Only a return value of exactly True approves; a missing callback,
   any other value, or an exception denies.

Path allowlist entries ending in "/" allow that directory and everything under it;
other entries are `fnmatch` patterns on the resolved path relative to the workspace
("*" allows everything). Command allowlist entries are argv prefixes, compared
exactly: ("python3", "-m", "unittest") allows that command with any extra arguments.
A git prefix must name a subcommand from `SAFE_GIT_SUBCOMMANDS`, such as
("git", "status"); a bare ("git",) is refused, since it would also allow aliases.

Known limits: this is an allowlist, not a sandbox. An allowed command can still read
or write anything the user can, or use the network (`python3 -m pip install` under a
("python3",) prefix); path rules cover only the built-in file tools. That holds for
git too: allowlisted subcommands that update the working tree (`switch`, `merge`,
`stash`, `cherry-pick`, `revert`) can change any tracked file, protected paths
included, and options such as `commit -F` can read files outside the workspace. git
also reads the user's own config, so settings there (`gpg.program`, `diff.external`,
`core.fsmonitor`, `core.pager`, aliases) can run other commands from any git command. Checks
happen before the action, so a process changing symlinks in between could race them,
and hard links are not detected.
"""

from __future__ import annotations

import enum
import fnmatch
import importlib.util
import os
import sys
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any, Callable, Iterable

_CHECK_PROTECTED = Path(__file__).resolve().parent.parent / "scripts" / "check_protected.py"

# Executables that are never run (compared by basename, case-insensitively).
NEVER_EXECUTABLES = frozenset({
    "gh", "curl", "wget", "ssh", "scp", "sftp", "rsync", "nc", "ncat", "netcat",
    "telnet", "ftp", "sudo", "su", "doas",
    "sh", "bash", "zsh", "dash", "ksh", "csh", "tcsh", "fish",
    "env", "xargs", "nohup", "exec", "command", "eval",
    "timeout", "gtimeout", "nice", "ionice", "time", "stdbuf", "caffeinate", "script",
    "osascript", "open", "xcrun", "chroot", "watch", "parallel", "busybox",
})

# git subcommands that use the network, push, or change config. Denied wherever they
# appear in the arguments, which over-denies (`git log push`) rather than miss one.
NEVER_GIT_WORDS = frozenset({
    "push", "send-pack", "fetch", "fetch-pack", "pull", "clone", "ls-remote", "remote",
    "submodule", "config", "daemon", "http-backend", "http-fetch", "http-push",
    "request-pull", "upload-pack", "receive-pack", "svn", "p4", "credential",
    # These run other programs.
    "difftool", "mergetool", "bisect", "maintenance", "filter-branch", "filter-repo",
    "instaweb", "web--browse",
})
# The only git subcommands a command allowlist entry may name. Left out on purpose:
# `grep` (-O runs a program), and `mv`, `rm`, `checkout`, `restore`, `reset`, which
# rewrite chosen paths directly.
SAFE_GIT_SUBCOMMANDS = frozenset({
    "status", "diff", "log", "show", "add", "commit", "switch", "branch", "rev-parse",
    "ls-files", "ls-tree", "cat-file", "blame", "stash", "tag", "merge", "cherry-pick",
    "revert", "describe", "shortlog",
})
# git options that override config, switch repositories or directories, reach a remote,
# or swap in other executables. Matched as `opt` or `opt=value` anywhere in argv, not
# only before the subcommand. That blocks more than needed on purpose: `git diff -c`
# and `git log -C` are denied too.
NEVER_GIT_OPTIONS = ("-c", "-C", "--config-env", "--exec-path", "--git-dir", "--work-tree",
                     "--namespace", "--super-prefix", "--upload-pack", "--receive-pack",
                     "--remote", "--extcmd", "--tool", "--output", "--no-index")
# git subcommands where `-n` means "skip hooks".
_GIT_NO_VERIFY_N = frozenset({"commit", "merge", "am"})

# Final path components that are never read or written: keys and credential files.
SECRET_NAME_PATTERNS = ("id_rsa*", "id_dsa*", "id_ecdsa*", "id_ed25519*", "*.pem", "*.key",
                        "*.p12", "*.pfx", "*.jks", "*.keystore", "*.ppk", "*.env",
                        "credentials*", ".git-credentials", ".netrc", ".pgpass", ".npmrc",
                        ".pypirc", "*.gpg")
# Directory names that are never read or written, anywhere in a path.
SECRET_DIR_NAMES = frozenset({".ssh", ".gnupg", ".aws", ".docker", ".kube"})


class ApprovalMode(enum.Enum):
    DENY = "deny"
    ASK = "ask"
    ALLOWLIST = "allowlist"


@dataclass(frozen=True)
class Decision:
    allowed: bool
    reason: str


AskCallback = Callable[[str, Any], Any]
_FROM_ENV = object()


def _load_check_protected():
    mod = sys.modules.get("check_protected")
    if mod is not None and Path(getattr(mod, "__file__", "") or "").resolve() == _CHECK_PROTECTED:
        return mod
    spec = importlib.util.spec_from_file_location("check_protected", _CHECK_PROTECTED)
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot load {_CHECK_PROTECTED}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    sys.modules.setdefault("check_protected", mod)
    return mod


_PROTECTED: tuple[str, ...] = _load_check_protected().PROTECTED


def protected_entries() -> tuple[str, ...]:
    """The protected-path list, imported from scripts/check_protected.py."""
    return _PROTECTED


def _allow(reason: str) -> Decision:
    return Decision(True, reason)


def _deny(reason: str) -> Decision:
    return Decision(False, reason)


def _folded_parts(path: Path | PurePosixPath | str) -> tuple[str, ...]:
    parts = PurePosixPath(path).parts if isinstance(path, str) else path.parts
    return tuple(p.casefold() for p in parts if p not in ("", "."))


def _within(child: Path, base: Path) -> bool:
    """True if child is base or under it, compared case-insensitively."""
    c, b = _folded_parts(child), _folded_parts(base)
    return c[:len(b)] == b


def _is_protected(rel: str) -> bool:
    r = rel.casefold()
    for entry in _PROTECTED:
        e = entry.casefold()
        if e.endswith("/"):
            if r == e[:-1] or r.startswith(e):
                return True
        elif r == e:
            return True
    return False


def _is_no_verify(arg: str) -> bool:
    """`--no-verify` or an abbreviation git would accept for it (at least `--no-v`)."""
    name = arg.split("=", 1)[0]
    return len(name) >= len("--no-v") and "--no-verify".startswith(name)


def _is_open_in_pager(arg: str) -> bool:
    """`--open-files-in-pager` or an abbreviation of it (at least `--open`)."""
    name = arg.split("=", 1)[0]
    return len(name) >= len("--open") and "--open-files-in-pager".startswith(name)


def _never_command(argv: list[str]) -> str | None:
    exe = os.path.basename(argv[0]).casefold()
    if exe in NEVER_EXECUTABLES:
        return f"{exe!r} is never allowed"
    if any(_is_no_verify(a) for a in argv[1:]):
        return "--no-verify is never allowed"
    if exe == "git":
        args = argv[1:]
        for a in args:
            if a in NEVER_GIT_WORDS:
                return f"git {a} is never allowed"
            if a.split("=", 1)[0] in NEVER_GIT_OPTIONS or "hookspath" in a.casefold():
                return f"git option {a.split('=', 1)[0]!r} is never allowed"
        if _GIT_NO_VERIFY_N & set(args) and any(
                a.startswith("-") and not a.startswith("--") and "n" in a[1:] for a in args):
            return "git -n (skip hooks) is never allowed"
        if any(_is_open_in_pager(a) for a in args) or ("grep" in args and any(
                a.startswith("-") and not a.startswith("--") and "O" in a[1:] for a in args)):
            return "git grep --open-files-in-pager is never allowed"
        if "rebase" in args and any(
                a.startswith("--exec") or (a.startswith("-") and not a.startswith("--")
                                           and "x" in a[1:]) for a in args):
            return "git rebase --exec is never allowed"
    return None


def _patterns(value: Any, name: str) -> tuple[str, ...]:
    if isinstance(value, (str, bytes)) or not isinstance(value, Iterable):
        raise TypeError(f"{name} must be a list of strings")
    out = tuple(value)
    if not all(isinstance(p, str) and p for p in out):
        raise TypeError(f"{name} must contain non-empty strings")
    return out


class Policy:
    def __init__(self, workspace: str | Path, read_allow: Iterable[str],
                 write_allow: Iterable[str], command_allow: Iterable[Iterable[str]],
                 mode: ApprovalMode, ask: AskCallback | None = None, *,
                 holdout: Iterable[str | Path] = (), private_dir: Any = _FROM_ENV) -> None:
        if not isinstance(mode, ApprovalMode):
            raise TypeError(f"mode must be an ApprovalMode, not {mode!r}")
        if ask is not None and not callable(ask):
            raise TypeError("ask must be callable")
        self.workspace = Path(workspace).resolve(strict=True)
        self.mode = mode
        self.ask = ask
        self.read_allow = _patterns(read_allow, "read_allow")
        self.write_allow = _patterns(write_allow, "write_allow")

        if isinstance(command_allow, (str, bytes)) or not isinstance(command_allow, Iterable):
            raise TypeError("command_allow must be a list of argv prefixes")
        prefixes = []
        for prefix in command_allow:
            if not isinstance(prefix, (tuple, list)):
                raise TypeError(f"command prefix must be a tuple of strings: {prefix!r}")
            prefix = tuple(prefix)
            if not prefix:
                raise ValueError("an empty command prefix would allow every command")
            if not all(isinstance(a, str) and a for a in prefix):
                raise TypeError(f"command prefix must contain non-empty strings: {prefix!r}")
            if (why := _never_command(list(prefix))) is not None:
                raise ValueError(f"cannot allowlist {prefix!r}: {why}")
            if (os.path.basename(prefix[0]).casefold() == "git"
                    and (len(prefix) < 2 or prefix[1] not in SAFE_GIT_SUBCOMMANDS)):
                raise ValueError(f"cannot allowlist {prefix!r}: a git prefix must name one "
                                 f"of {sorted(SAFE_GIT_SUBCOMMANDS)}")
            prefixes.append(prefix)
        self.command_allow = tuple(prefixes)

        if isinstance(holdout, (str, bytes, Path)) or not isinstance(holdout, Iterable):
            raise TypeError("holdout must be a list of paths")
        self.holdout = tuple((self.workspace / h).resolve() for h in holdout)

        if private_dir is _FROM_ENV:
            private_dir = os.environ.get("SPORTS_LAB_PRIVATE_DIR") or None
        self.private_dir = Path(private_dir).expanduser().resolve() if private_dir else None

    # --- public checks ----------------------------------------------------------------

    def check_read(self, path: Any) -> Decision:
        return self._check_path("read", path, self.read_allow)

    def check_write(self, path: Any) -> Decision:
        return self._check_path("write", path, self.write_allow)

    def check_command(self, argv: Any) -> Decision:
        if not isinstance(argv, (list, tuple)) or not argv:
            return _deny("argv must be a non-empty list")
        argv = list(argv)
        if not all(isinstance(a, str) and a for a in argv):
            return _deny("argv must contain only non-empty strings")
        if (why := _never_command(argv)) is not None:
            return _deny(why)
        allowlisted = any(argv[:len(p)] == list(p) for p in self.command_allow)
        return self._decide("command", argv, allowlisted)

    # --- internals --------------------------------------------------------------------

    def _check_path(self, kind: str, path: Any, allow: tuple[str, ...]) -> Decision:
        if not isinstance(path, str) or not path or "\x00" in path:
            return _deny("path must be a non-empty string")
        if Path(path).is_absolute():
            return _deny(f"absolute paths are not allowed: {path!r}")
        try:
            resolved = (self.workspace / path).resolve()
        except (OSError, RuntimeError, ValueError) as exc:
            return _deny(f"cannot resolve {path!r}: {type(exc).__name__}")
        if resolved != self.workspace and self.workspace not in resolved.parents:
            return _deny(f"path is outside the workspace: {path!r}")
        rel = resolved.relative_to(self.workspace).as_posix()
        literal = os.path.normpath(path).replace(os.sep, "/")

        if (why := self._hard_path_denial(kind, rel, literal, resolved)) is not None:
            return _deny(why)
        return self._decide(kind, path, self._path_allowlisted(rel, allow))

    def _hard_path_denial(self, kind: str, rel: str, literal: str,
                          resolved: Path) -> str | None:
        for candidate in (rel, literal):
            parts = PurePosixPath(candidate).parts
            if any(fnmatch.fnmatch(p.casefold(), ".env*") for p in parts):
                return f".env files are never {kind}able: {candidate!r}"
            if any(p.casefold() in SECRET_DIR_NAMES for p in parts):
                return f"credential directories are never {kind}able: {candidate!r}"
            if parts and any(fnmatch.fnmatch(parts[-1].casefold(), pat)
                             for pat in SECRET_NAME_PATTERNS):
                return f"key and credential files are never {kind}able: {candidate!r}"
        if self.private_dir is not None and _within(resolved, self.private_dir):
            return "the private directory is off limits"
        for h in self.holdout:
            if _within(resolved, h):
                return "the holdout is off limits"
        if kind == "write":
            for candidate in (rel, literal):
                if _is_protected(candidate):
                    return f"protected path: {candidate!r}"
                if ".git" in _folded_parts(candidate):
                    return f"the git directory is never writable: {candidate!r}"
        return None

    @staticmethod
    def _path_allowlisted(rel: str, allow: tuple[str, ...]) -> bool:
        for entry in allow:
            if entry == "*":
                return True
            if entry.endswith("/"):
                if rel == entry[:-1] or rel.startswith(entry):
                    return True
            elif fnmatch.fnmatchcase(rel, entry):
                return True
        return False

    def _decide(self, kind: str, subject: Any, allowlisted: bool) -> Decision:
        if self.mode is ApprovalMode.DENY or (self.mode is ApprovalMode.ALLOWLIST and allowlisted):
            if allowlisted:
                return _allow(f"{kind} allowlisted")
            return _deny(f"not on the {kind} allowlist")
        return self._ask(kind, subject)

    def _ask(self, kind: str, subject: Any) -> Decision:
        if self.ask is None:
            return _deny(f"{kind} needs approval and no approval callback is set")
        copy = list(subject) if isinstance(subject, list) else subject
        try:
            answer = self.ask(kind, copy)
        except Exception as exc:  # fail closed
            return _deny(f"approval callback failed: {type(exc).__name__}")
        if answer is True:
            return _allow(f"{kind} approved by callback")
        return _deny(f"{kind} declined by callback")
