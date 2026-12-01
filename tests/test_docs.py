"""What the documentation promises is checked against what the code does."""

from __future__ import annotations

import importlib.util
import re
import subprocess
import sys
import tomllib
from pathlib import Path
from types import ModuleType

import pytest

from whatships import cli, gitrepo
from whatships.config import LONG_LIVED, WATCH, _build
from whatships.gitrepo import Repo
from whatships.render import markdown, text
from whatships.report import build
from whatships.settings import _LANGUAGE

ROOT = Path(__file__).resolve().parent.parent
README = (ROOT / "README.md").read_text(encoding="utf-8")
CONFIGURATION = (ROOT / "docs" / "configuration.md").read_text(encoding="utf-8")
SECURITY = (ROOT / "SECURITY.md").read_text(encoding="utf-8")


def load_demo() -> ModuleType:
    spec = importlib.util.spec_from_file_location("whatships_demo", ROOT / "examples" / "demo.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def shop(tmp_path_factory: pytest.TempPathFactory) -> Path:
    path: Path = load_demo().make(tmp_path_factory.mktemp("demo") / "shop")
    return path


def test_the_example_report_is_what_the_demo_prints(shop: Path) -> None:
    demo = load_demo()
    config = demo.Config(ticket_url="https://shop.example/tickets/{ticket}", terraform_paths=["infra/prod"])
    report = build(Repo(shop), "main", "stage", config)
    expected = (ROOT / "docs" / "example-report.md").read_text(encoding="utf-8")
    assert markdown.render(report, marker=False) == expected, (
        "regenerate it: python examples/demo.py > docs/example-report.md"
    )


def test_the_terminal_output_in_the_readme_is_real(shop: Path) -> None:
    demo = load_demo()
    config = demo.Config(ticket_url="https://shop.example/tickets/{ticket}", terraform_paths=["infra/prod"])
    out = text.render(build(Repo(shop), "main", "stage", config))
    sample = README.split("$ whatships --base main --head stage\n", 1)[1].split("\n...\n", 1)[0]
    assert out.startswith(sample + "\n"), "the README shows output the command does not print"


def test_the_demo_runs_as_a_script() -> None:
    done = subprocess.run(
        [sys.executable, str(ROOT / "examples" / "demo.py"), "--format", "text"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert done.returncode == 0 and done.stdout.startswith("What ships: stage -> main")


def test_every_option_the_readme_uses_exists() -> None:
    parser = cli._parser()
    known = {
        option
        for action in parser._subparsers._group_actions[0].choices["report"]._actions
        for option in action.option_strings
    }  # type: ignore[union-attr]
    used = set(re.findall(r"whatships(?: \w+)? (--[a-z-]+)", README)) | set(
        re.findall(r"`(--[a-z-]+)", README + CONFIGURATION)
    )
    assert used and used <= known, f"not options of the command: {sorted(used - known)}"


def test_the_configuration_examples_are_valid() -> None:
    for document in (README, CONFIGURATION):
        for block in re.findall(r"```toml\n(.*?)```", document, re.DOTALL):
            _build(tomllib.loads(block), "the documentation")
    assert len(re.findall(r"```toml\n", README + CONFIGURATION)) == 2


def test_the_documented_defaults_are_the_defaults() -> None:
    row = next(line for line in CONFIGURATION.splitlines() if line.startswith("| `long_lived`"))
    assert re.findall(r"`([^`]+)`", row.split("|")[2]) == list(LONG_LIVED)
    watch = next(line for line in CONFIGURATION.splitlines() if line.startswith("| `[watch]`"))
    assert watch.split("|")[2].strip() == ", ".join(WATCH)


def test_the_languages_named_are_the_languages_read() -> None:
    line = next(part for part in README.split("\n\n") if part.startswith("Environment variables the code **now reads"))
    named = {
        "Python": "python",
        "JavaScript": "javascript",
        "TypeScript": "javascript",
        "Go": "go",
        "Ruby": "ruby",
        "Rust": "rust",
        "PHP": "php",
        "Java": "jvm",
        "Kotlin": "jvm",
        "C#": "dotnet",
    }
    for name in named:
        assert name in line, f"{name} is read and not named"
    assert set(named.values()) == set(_LANGUAGE.values())


def test_the_action_documents_its_inputs_and_outputs() -> None:
    action = (ROOT / "action.yml").read_text(encoding="utf-8")
    inputs = re.findall(r"^  ([a-z-]+):\n    description", action.split("outputs:")[0], re.MULTILINE)
    listed = README.split("Inputs: ", 1)[1].split("(", 1)[0]
    assert re.findall(r"`([a-z-]+)`", listed) == inputs
    # every output the action declares is one the command writes
    outputs = set(re.findall(r"steps\.report\.outputs\.([a-z-]+)", action))
    assert outputs <= {
        "level",
        "commits",
        "pull-requests",
        "direct-commits",
        "migrations",
        "infrastructure-changes",
        "settings",
        "attention",
        "check",
    }


def test_only_the_git_commands_the_security_notes_list_are_run(shop: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    listed = set(re.findall(r"`([a-z-]+)(?: --get)?`", SECURITY.split("fixed subcommands (", 1)[1].split(")", 1)[0]))
    ran: set[str] = set()
    real = subprocess.run

    def spy(command: list[str], *args: object, **kwargs: object) -> object:
        if command[0] == "git":
            words = [word for word in command[1:] if not word.startswith("-")]
            skip = {str(shop), "core.quotepath=off"}
            ran.add(next(word for word in words if word not in skip and not Path(word).exists()))
        return real(command, *args, **kwargs)  # type: ignore[call-overload]

    monkeypatch.setattr(gitrepo.subprocess, "run", spy)
    assert (
        cli.main(
            ["-C", str(shop), "--base", "main", "--head", "stage", "-f", "json", "-o", str(shop.parent / "out.json")]
        )
        == 0
    )
    assert (
        cli.main(["-C", str(shop), "--base", "main", "--last", "-o", str(shop.parent / "out.txt")]) == 2
    )  # no promotion merged yet
    assert ran and ran <= listed, f"run and not listed: {sorted(ran - listed)}"


def test_nothing_is_written_into_the_repository(shop: Path) -> None:
    def state() -> tuple[str, str, list[str]]:
        status = subprocess.run(
            ["git", "-C", str(shop), "status", "--porcelain", "--ignored"], capture_output=True, text=True, check=True
        ).stdout
        refs = subprocess.run(
            ["git", "-C", str(shop), "for-each-ref"], capture_output=True, text=True, check=True
        ).stdout
        return status, refs, sorted(str(p.relative_to(shop)) for p in shop.rglob("*") if ".git" not in p.parts)

    before = state()
    assert (
        cli.main(
            ["-C", str(shop), "--base", "main", "--head", "stage", "-f", "markdown", "-o", str(shop.parent / "r.md")]
        )
        == 0
    )
    assert state() == before
