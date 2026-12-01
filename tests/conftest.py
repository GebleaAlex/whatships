"""Repositories built for a test: real git, real merges, nothing mocked."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

from whatships.gitrepo import Repo


class Sandbox:
    """A repository in a temporary directory, with the few moves a history needs."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.clock = 1_700_000_000
        path.mkdir(parents=True, exist_ok=True)
        self.git("init", "-q", "-b", "main")
        self.git("config", "user.name", "Test Author")
        self.git("config", "user.email", "test@example.com")
        self.git("config", "commit.gpgsign", "false")
        self.git("config", "core.autocrlf", "false")

    def git(self, *args: str, author: str | None = None) -> str:
        self.clock += 60
        stamp = f"{self.clock} +0000"
        env = {**os.environ, "GIT_AUTHOR_DATE": stamp, "GIT_COMMITTER_DATE": stamp, "GIT_CONFIG_GLOBAL": os.devnull}
        env["GIT_CONFIG_NOSYSTEM"] = "1"
        if author:
            env["GIT_AUTHOR_NAME"] = author
        done = subprocess.run(
            ["git", "-C", str(self.path), *args], capture_output=True, text=True, env=env, check=False
        )
        if done.returncode != 0:
            raise AssertionError(f"git {' '.join(args)} failed: {done.stderr}")
        return done.stdout.strip()

    def write(self, files: dict[str, str | None]) -> None:
        for name, content in files.items():
            target = self.path / name
            if content is None:
                target.unlink()
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8", newline="\n")

    def commit(self, message: str, files: dict[str, str | None] | None = None, *, author: str | None = None) -> str:
        if files is not None:
            self.write(files)
        self.git("add", "-A")
        self.git("commit", "-q", "--allow-empty", "-m", message, author=author)
        return self.git("rev-parse", "HEAD")

    def branch(self, name: str, start: str | None = None) -> None:
        self.git("checkout", "-q", "-b", name, *([start] if start else []))

    def checkout(self, name: str) -> None:
        self.git("checkout", "-q", name)

    def merge(self, branch: str, message: str, body: str = "") -> str:
        """A merge commit, as the merge button makes it."""
        args = ["merge", "-q", "--no-ff", branch, "-m", message]
        if body:
            args += ["-m", body]
        self.git(*args)
        return self.git("rev-parse", "HEAD")

    def pull_request(self, number: int, branch: str, title: str, into: str, owner: str = "acme") -> str:
        """Merge ``branch`` into ``into`` the way GitHub does."""
        self.checkout(into)
        return self.merge(branch, f"Merge pull request #{number} from {owner}/{branch}", title)

    def squash(self, number: int, branch: str, title: str, into: str, *, author: str | None = None) -> str:
        """One commit for the whole branch, written as its author, as the squash button does."""
        self.checkout(into)
        self.git("merge", "-q", "--squash", branch)
        self.git("commit", "-q", "-m", f"{title} (#{number})", author=author)
        return self.git("rev-parse", "HEAD")

    def feature(
        self,
        branch: str,
        files: dict[str, str | None],
        message: str = "work",
        *,
        start: str = "develop",
        author: str | None = None,
    ) -> None:
        """A branch off ``start`` with one commit on it."""
        self.checkout(start)
        self.branch(branch)
        self.commit(message, files, author=author)

    @property
    def repo(self) -> Repo:
        return Repo(self.path)


@pytest.fixture
def sandbox(tmp_path: Path) -> Sandbox:
    return Sandbox(tmp_path / "repo")


@pytest.fixture
def flow(sandbox: Sandbox) -> Sandbox:
    """main, stage and develop at the same first commit: the layout of a promotion flow."""
    sandbox.commit("start", {"README.md": "hello\n"})
    sandbox.branch("develop")
    sandbox.branch("stage")
    sandbox.checkout("develop")
    return sandbox
