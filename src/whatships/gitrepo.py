"""Everything whatships knows comes from here: a repository, asked through the git command.

Nothing is checked out and nothing is written. Paths go through NUL-separated output, so a file
name with spaces, quotes or non-ASCII letters is read as it is.
"""

from __future__ import annotations

import contextlib
import os
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path

from .model import Commit

# NUL is the one byte a commit message, an author or a path cannot hold, so it is the only safe
# separator: anything else can be written into a message to forge the record after it.
_LOG_FIELDS = ["%H", "%P", "%an", "%at", "%s", "%b"]
_LOG_FORMAT = "%x00".join(_LOG_FIELDS)
_SHA = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?")
_FILES_MARK = "\x1e"
MAX_BLOB = 2_000_000  # bytes of one file read into memory; a migration or a .tf file is far smaller


class GitError(RuntimeError):
    """git could not do what was asked; the message says what, in terms the user can act on."""


@dataclass(frozen=True, slots=True)
class FileChange:
    status: str  # A, M, D, R, T (type change, e.g. file to symlink)
    path: str
    old_path: str | None = None  # for a rename


class Repo:
    def __init__(self, path: str | os.PathLike[str] = ".") -> None:
        self.path = Path(path)
        try:
            top = self._run(["rev-parse", "--show-toplevel"]).decode("utf-8", "replace").strip()
        except GitError as error:
            try:  # a bare repository has no work tree, and everything here reads commits, not files
                top = self._run(["rev-parse", "--absolute-git-dir"]).decode("utf-8", "replace").strip()
            except GitError:
                raise GitError(f"{self.path} is not inside a git repository") from error
        self.root = Path(top)

    # -- running git -------------------------------------------------------------------------

    def _run(self, args: list[str], *, stdin: bytes | None = None, ok: tuple[int, ...] = (0,)) -> bytes:
        command = ["git", "-C", str(self.path), "-c", "core.quotepath=off", "--no-pager", *args]
        environment = {**os.environ, "GIT_TERMINAL_PROMPT": "0", "GIT_OPTIONAL_LOCKS": "0", "LC_ALL": "C"}
        environment["GIT_LITERAL_PATHSPECS"] = "1"  # a directory may be called ":!prod": it is a name, not magic
        try:
            done = subprocess.run(command, input=stdin, capture_output=True, env=environment, check=False)
        except FileNotFoundError as error:
            raise GitError("git is not installed, or not on the PATH") from error
        if done.returncode not in ok:
            reason = done.stderr.decode("utf-8", "replace").strip().splitlines()
            raise GitError(reason[-1] if reason else f"git {args[0]} failed")
        return done.stdout

    def git(self, *args: str, ok: tuple[int, ...] = (0,)) -> str:
        return self._run(list(args), ok=ok).decode("utf-8", "replace")

    # -- refs --------------------------------------------------------------------------------

    def resolve(self, ref: str) -> str:
        """The commit ``ref`` names. A branch that exists only on the remote, as in CI, is found there.

        A branch comes before a tag of the same name (git itself would take the tag): the two sides
        of a promotion are branches, and a tag that marks what was deployed is often named after one.
        """
        if ref.startswith("-") or not ref.strip() or "\0" in ref or "\n" in ref:
            # never let a ref be read as an option
            raise GitError(f"there is no commit named {ref!r} in this repository.")
        for candidate in (f"refs/heads/{ref}", ref, f"refs/remotes/origin/{ref}", f"origin/{ref}"):
            found = self.git("rev-parse", "--verify", "--quiet", f"{candidate}^{{commit}}", ok=(0, 1)).strip()
            if found:
                return found
        hint = " The clone is shallow: fetch with full history (fetch-depth: 0)." if self.is_shallow() else ""
        raise GitError(f"there is no commit named {ref!r} in this repository.{hint}")

    def merge_base(self, a: str, b: str) -> str | None:
        return self.git("merge-base", a, b, ok=(0, 1)).strip() or None

    def is_shallow(self) -> bool:
        return self.git("rev-parse", "--is-shallow-repository", ok=(0, 128)).strip() == "true"

    def is_ancestor(self, older: str, newer: str) -> bool:
        return (
            subprocess.run(
                ["git", "-C", str(self.path), "merge-base", "--is-ancestor", older, newer],
                capture_output=True,
                check=False,
            ).returncode
            == 0
        )

    def remote_slug(self, remote: str = "origin") -> tuple[str, str] | None:
        """``(host, "owner/name")`` of the remote, or ``None`` when there is none or it is a path."""
        url = self.git("config", "--get", f"remote.{remote}.url", ok=(0, 1)).strip()
        if not url or url.startswith(("/", ".", "~", "\\", "file:")) or re.match(r"^[A-Za-z]:[\\/]", url):
            return None  # a directory on this machine, not a host
        found = re.match(r"^(?:https?://|ssh://|git://)?(?:[^@/]+@)?([^:/]+)[:/](?:\d+/)?(.+?)(?:\.git)?/?$", url)
        if not found or "/" not in found.group(2) or found.group(1) in ("", ".", ".."):
            return None
        host, slug = found.group(1), found.group(2)
        if port := re.match(r"https?://(?:[^@/]+@)?[^:/]+:(\d+)/", url):
            host = f"{host}:{port.group(1)}"  # where its pages are served, too
        if slug.startswith("/") or not re.fullmatch(r"[\w.-]+(?::\d+)?", host) or not re.fullmatch(r"[\w.~/-]+", slug):
            return None  # a path on a server, or nothing a link could be made of
        return host, slug

    # -- history -----------------------------------------------------------------------------

    def commits(self, base: str, head: str, *, limit: int | None = None) -> list[Commit]:
        """Commits on ``head`` that ``base`` does not have, newest first, children before parents."""
        args = ["log", "--topo-order", "-z", f"--format={_LOG_FORMAT}"]
        if limit is not None:
            args.append(f"--max-count={limit}")
        fields = self.git(*args, f"{base}..{head}", "--").split("\0")
        commits = []
        for start in range(0, len(fields) - len(_LOG_FIELDS) + 1, len(_LOG_FIELDS)):
            sha, parents, author, timestamp, subject, body = fields[start : start + len(_LOG_FIELDS)]
            if not _SHA.fullmatch(sha):
                raise GitError("git log printed something that is not a list of commits")
            when = int(timestamp) if timestamp.isdigit() else 0
            commits.append(Commit(sha, parents.split(), author, when, subject, body.strip()))
        return commits

    def files_by_commit(self, base: str, head: str) -> dict[str, list[str]]:
        """The files each commit of the range touched. Merges are left out: their parents say it all."""
        out = self._run(
            ["log", "--no-merges", "--name-only", "-z", f"--format={_FILES_MARK}%H", f"{base}..{head}", "--"]
        )
        files: dict[str, list[str]] = {}
        current: list[str] | None = None
        for token in out.decode("utf-8", "replace").split("\0"):
            token = token.removeprefix("\n")
            if token.startswith(_FILES_MARK) and _SHA.fullmatch(token[1:]):
                current = files.setdefault(token[1:], [])
            elif token and current is not None:
                current.append(token)
        return files

    def changed_files(self, old: str, new: str) -> list[FileChange]:
        """What differs between two trees, with renames followed."""
        out = self._run(["diff", "--name-status", "-M", "-z", "--no-ext-diff", old, new, "--"])
        tokens = out.decode("utf-8", "replace").split("\0")
        changes, index = [], 0
        while index < len(tokens) - 1:
            status = tokens[index]
            if not status:
                index += 1
                continue
            if status[0] in "RC" and index + 2 < len(tokens):
                kind = "R" if status[0] == "R" else "A"  # a copy is a new file
                changes.append(FileChange(kind, tokens[index + 2], tokens[index + 1] if kind == "R" else None))
                index += 3
            else:
                changes.append(FileChange(status[0], tokens[index + 1]))
                index += 2
        return changes

    # -- content -----------------------------------------------------------------------------

    def list_files(self, ref: str, directories: list[str] | None = None) -> list[str]:
        """Every file under ``directories`` (the whole tree when none are given) at ``ref``."""
        args = ["ls-tree", "-r", "-z", "--name-only", ref, "--"]
        args += [d if d not in ("", ".") else "." for d in (directories or ["."])]
        out = self._run(args, ok=(0, 128))
        return [name for name in out.decode("utf-8", "replace").split("\0") if name]

    def read_many(self, ref: str, paths: list[str]) -> dict[str, str]:
        """The text of ``paths`` at ``ref``. Missing files, binary files and very large ones are left out."""
        wanted = [p for p in dict.fromkeys(paths) if "\n" not in p]
        if not wanted:
            return {}
        request = "".join(f"{ref}:{path}\n" for path in wanted).encode()
        out = self._run(["cat-file", "--batch"], stdin=request)
        found: dict[str, str] = {}
        position = 0
        for path in wanted:
            end = out.find(b"\n", position)
            if end == -1:
                break
            header = out[position:end].split()
            position = end + 1
            if len(header) < 3 or header[-1] == b"missing" or not header[-1].isdigit():
                continue
            size = int(header[-1])
            blob = out[position : position + size]
            position += size + 1
            if header[-2] != b"blob" or size > MAX_BLOB:
                continue
            if blob.startswith((b"\xff\xfe", b"\xfe\xff")):  # UTF-16, as SQL Server's tools save a script
                with contextlib.suppress(UnicodeDecodeError):
                    found[path] = blob.decode("utf-16")
                continue
            if b"\0" in blob[:8000]:
                continue
            found[path] = blob.decode("utf-8-sig", "replace")
        return found

    def read(self, ref: str, path: str) -> str | None:
        return self.read_many(ref, [path]).get(path)

    def words_present(self, ref: str, words: list[str]) -> set[str]:
        """Which of ``words`` appear, as whole words, anywhere in the tree at ``ref``."""
        present: set[str] = set()
        for start in range(0, len(words), 200):
            batch = [w for w in words[start : start + 200] if re.fullmatch(r"\w+", w)]
            if not batch:
                continue
            args = ["grep", "-h", "-o", "-w", "-I", "-F"]
            for word in batch:
                args += ["-e", word]
            out = self.git(*args, ref, "--", ok=(0, 1))
            present.update(line.strip() for line in out.splitlines())
        return present & set(words)
