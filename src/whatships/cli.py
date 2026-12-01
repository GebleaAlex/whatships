"""The ``whatships`` command."""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from pathlib import Path
from typing import Any

from . import __version__
from .config import Config, ConfigError, load
from .github import GitHub, GitHubError, enricher
from .gitrepo import GitError, Repo
from .model import Report
from .render import markdown, slack
from .render import text as plain
from .render.safe import escaped
from .report import Options, build, last_promotion
from .terraform.plan import PlanError

_COMMANDS = ("report", "comment", "version")
_EPILOG = """\
examples:
  whatships                                  what the current branch would bring to production
  whatships --base main --head stage         the same, with both named
  whatships --last                           what the last promotion merged into production shipped
  whatships --base v1.4.0 --head v1.5.0      between two tags
  whatships --plan plan.json                 with what `terraform show -json` says an apply will do
  whatships --format markdown -o report.md   as a file
  whatships comment --pr 123                 as a comment on the pull request, updated in place
"""


def main(argv: list[str] | None = None) -> int:
    arguments = list(sys.argv[1:] if argv is None else argv)
    if not arguments or arguments[0] not in (*_COMMANDS, "-h", "--help", "--version"):
        arguments.insert(0, "report")
    parser = _parser()
    args = parser.parse_args(arguments)
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):  # the arrows and dots of a report, on a console that is not UTF-8
            stream.reconfigure(encoding="utf-8", errors="replace")
    if args.command == "version":
        print(f"whatships {__version__}")
        return 0
    try:
        return _run(args)
    except (GitError, ConfigError, PlanError, GitHubError) as error:
        print(f"whatships: {error}", file=sys.stderr)
        return 2
    except BrokenPipeError:
        return 0
    except OSError as error:  # a file that cannot be read or written: say which, without a traceback
        named = f" ({error.filename})" if error.filename else ""
        print(f"whatships: {error.strerror or error}{named}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        return 130


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="whatships",
        description="What ships with this promotion: pull requests, database migrations, infrastructure changes and new settings between two branches.",
        epilog=_EPILOG,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--version", action="version", version=f"whatships {__version__}")
    commands = parser.add_subparsers(dest="command")

    def common(sub: argparse.ArgumentParser) -> None:
        sub.add_argument(
            "--base",
            help="what production runs: a branch, tag or commit (default: from the configuration, else main or master)",
        )
        sub.add_argument(
            "--head", help="what is being promoted (default: from the configuration, else the current commit)"
        )
        sub.add_argument(
            "--last", action="store_true", help="report the most recent promotion already merged into the base"
        )
        sub.add_argument("--merge", metavar="COMMIT", help="report what one merge commit brought in")
        sub.add_argument("-C", "--repo", default=".", metavar="PATH", help="the repository (default: here)")
        sub.add_argument(
            "--config",
            metavar="FILE",
            help="a configuration file (default: .whatships.toml, or [tool.whatships] in pyproject.toml)",
        )
        sub.add_argument(
            "--plan",
            action="append",
            default=[],
            metavar="[DIR=]FILE",
            help="a Terraform plan as JSON (terraform show -json); may be repeated, one per stack. "
            "DIR= says which directory the plan was made in, when two stacks declare the same resources",
        )
        sub.add_argument(
            "--no-github",
            action="store_true",
            help="do not ask GitHub for titles, authors and labels, even with a token",
        )
        sub.add_argument("--title", help="the heading of the report (default: What ships)")
        sub.add_argument(
            "--fail-on",
            choices=("attention", "check", "never"),
            default="never",
            help="exit with 1 when the report has something at this level or worse",
        )
        sub.add_argument("--limit", type=int, default=20_000, help=argparse.SUPPRESS)

    report = commands.add_parser(
        "report",
        help="print the report (the default command)",
        epilog=_EPILOG,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    common(report)
    report.add_argument("-f", "--format", choices=("text", "markdown", "json", "slack"), default="text")
    report.add_argument("-o", "--output", metavar="FILE", help="write there instead of printing")
    report.add_argument("--color", choices=("auto", "always", "never"), default="auto")

    comment = commands.add_parser(
        "comment", help="write the report as a comment on a pull request, replacing the one from the last run"
    )
    common(comment)
    comment.add_argument("--pr", type=int, help="the pull request number (default: the one the workflow runs for)")
    comment.add_argument(
        "--repository", metavar="OWNER/NAME", help="default: from GITHUB_REPOSITORY, else the origin remote"
    )
    comment.add_argument("--dry-run", action="store_true", help="print the comment instead of posting it")
    comment.add_argument(
        "--allow-failure", action="store_true", help="if the comment cannot be written, print the report and go on"
    )

    commands.add_parser("version", help="print the version")
    return parser


def _event() -> dict[str, Any]:
    """The event a GitHub Actions workflow runs for, when there is one."""
    path = os.environ.get("GITHUB_EVENT_PATH")
    if not path or not Path(path).is_file():
        return {}
    try:
        loaded = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return loaded if isinstance(loaded, dict) else {}


_MERGE_SUBJECT = re.compile(r"Merge pull request #\d+ from [^/\s]+/(\S+)|Merge (?:remote-tracking )?branch '([^']+)'")


def _merged(repo: Repo, commit: str, base_name: str, otherwise: str) -> tuple[str, str, str, str, bool]:
    """The range for what one merge commit brought to its first parent, whatever the number of parents."""
    subject = repo.git("log", "-1", "--format=%s", commit).strip()
    named = _MERGE_SUBJECT.match(subject)
    head_name = (named.group(1) or named.group(2)) if named else otherwise
    return f"{commit}^1", commit, base_name, head_name, True


def _range(args: argparse.Namespace, repo: Repo, config: Config) -> tuple[str, str, str, str, bool]:
    """``(base, head, base name, head name, without the head)``: the commits to compare and what to call them."""
    if args.merge:
        commit = repo.resolve(args.merge)
        parents = repo.git("rev-list", "--parents", "-n", "1", commit).split()[1:]
        if len(parents) < 2:
            raise GitError(
                f"{args.merge} is not a merge commit: it has {len(parents)} parent{'s' if len(parents) != 1 else ''}"
            )
        return _merged(repo, commit, args.base or config.base or "before", commit[:8])
    base = args.base or config.base
    if args.last:
        base = base or _default_base(repo)
        found = last_promotion(repo, base, config)
        if found is None:
            raise GitError(f"no merge commit was found on {base}: there is no earlier promotion to report")
        return _merged(repo, found, base, "promoted")
    head = args.head or config.head
    if args.base and not args.head and ".." in args.base:
        # --base main..stage, as git would be told: the two ends of the range
        left, _, right = args.base.partition("...") if "..." in args.base else args.base.partition("..")
        if left and right:
            return left, right, left, right, False
        raise GitError(f"{args.base!r} names one end of a range: give both, as in --base main --head stage")
    pull_request = _event().get("pull_request") or {}
    if not base and not head and isinstance(pull_request, dict) and pull_request:
        # in a pull_request workflow the checkout is a merge commit; the event names the two sides
        base_ref, head_ref = pull_request.get("base") or {}, pull_request.get("head") or {}
        if isinstance(base_ref, dict) and isinstance(head_ref, dict) and base_ref.get("sha") and head_ref.get("sha"):
            names = str(base_ref.get("ref") or "base"), str(head_ref.get("ref") or "head")
            return str(base_ref["sha"]), str(head_ref["sha"]), names[0], names[1], False
    base = base or _default_base(repo)
    if not head:
        current = repo.git("rev-parse", "--abbrev-ref", "HEAD", ok=(0, 128)).strip()
        return base, "HEAD", base, current if current and current != "HEAD" else "HEAD", False
    return base, head, base, head, False


def _default_base(repo: Repo) -> str:
    for candidate in ("main", "master", "production", "prod"):
        try:
            repo.resolve(candidate)
        except GitError:
            continue
        return candidate
    raise GitError("which branch is production? Say it with --base, or set base in .whatships.toml")


def _text_of(path: str, what: str, error_type: type[Exception]) -> str:
    """A file given on the command line, as text, whichever way a shell wrote it."""
    try:
        raw = Path(path).read_bytes()
    except OSError as error:
        raise error_type(f"cannot read {what} {path}: {error.strerror or error}") from error
    try:
        if raw.startswith((b"\xff\xfe", b"\xfe\xff")):  # what `>` writes in Windows PowerShell
            return raw.decode("utf-16")
        return raw.decode("utf-8-sig")
    except UnicodeDecodeError as error:
        raise error_type(f"{what} {path} is not text in UTF-8") from error


def _labels(paths: list[str]) -> dict[str, str]:
    """A short name for each path that still tells them apart: ``a/plan.json`` and ``b/plan.json``."""
    parts = {path: Path(path).as_posix().split("/") for path in paths}
    labels: dict[str, str] = {}
    for path, pieces in parts.items():
        for length in range(1, len(pieces) + 1):
            label = "/".join(pieces[-length:])
            if sum(1 for other in parts.values() if "/".join(other[-length:]) == label) == 1:
                break
        labels[path] = label
    return labels


def _plans(given: list[str], options: Options) -> None:
    placed: dict[str, str] = {}  # path -> the directory it was said to be for
    for value in dict.fromkeys(given):
        directory, _, path = value.partition("=")
        if "=" in value and directory and path and not Path(value).is_file():
            placed[path] = directory.replace("\\", "/").strip("/") or "."
        else:
            placed.setdefault(value, "")
    labels = _labels(list(placed))
    for path, directory in placed.items():
        label = directory or labels[path]
        if label in options.plans:
            label = f"{label} ({labels[path]})"
        options.plans[label] = _text_of(path, "the plan", PlanError)
        if directory:
            options.plan_directories[label] = directory


def _build(args: argparse.Namespace) -> tuple[Report, Repo]:
    repo = Repo(args.repo)
    config = (
        load(repo.root, _text_of(args.config, "the configuration", ConfigError)) if args.config else load(repo.root)
    )
    base, head, base_name, head_name, without_head = _range(args, repo, config)
    options = Options(limit=max(1, args.limit), names=(base_name, head_name), without_head=without_head)
    _plans(args.plan, options)
    token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
    slug = os.environ.get("GITHUB_REPOSITORY") or getattr(args, "repository", None)
    remote = repo.remote_slug()
    if not slug and remote is not None and (remote[0] == "github.com" or os.environ.get("GITHUB_API_URL")):
        slug = remote[1]
    if token and slug and not args.no_github:
        client = GitHub(token, os.environ.get("GITHUB_API_URL", "https://api.github.com"))
        options.enrich = enricher(client, slug, config.is_long_lived)
    return build(repo, base, head, config, options), repo


def _exit_code(report: Report, fail_on: str) -> int:
    if fail_on == "never":
        return 0
    levels = {"attention": ("attention",), "check": ("attention", "check")}[fail_on]
    return 1 if report.level in levels else 0


def _for_actions(report: Report, body: str) -> None:
    """Inside GitHub Actions: the report as the job summary, and its numbers as step outputs."""
    if os.environ.get("GITHUB_ACTIONS") != "true":
        return
    summary, output = os.environ.get("GITHUB_STEP_SUMMARY"), os.environ.get("GITHUB_OUTPUT")
    try:
        if summary:
            with open(summary, "a", encoding="utf-8") as handle:
                handle.write(body + "\n")
        if output:
            counts = report.to_dict()["counts"]
            with open(output, "a", encoding="utf-8") as handle:
                handle.write(f"level={report.level}\n")
                for name, value in counts.items():
                    handle.write(f"{name.replace('_', '-')}={value}\n")
    except OSError:
        pass  # the report itself matters more than where else it could have gone


def _run(args: argparse.Namespace) -> int:
    report, repo = _build(args)
    if args.command == "comment":
        return _comment(args, report, repo)
    if args.format == "json":
        out = escaped(json.dumps(report.to_dict(), indent=2, ensure_ascii=False)) + "\n"
    elif args.format == "markdown":
        out = markdown.render(report, limit=None, marker=False, title=args.title)
    elif args.format == "slack":
        out = escaped(json.dumps(slack.render(report), ensure_ascii=False)) + "\n"
    else:
        colour = args.color == "always" or (
            args.color == "auto" and not args.output and sys.stdout.isatty() and not os.environ.get("NO_COLOR")
        )
        out = plain.render(report, colour=colour)
    if args.output:
        Path(args.output).write_text(out, encoding="utf-8", newline="\n")
    else:
        sys.stdout.write(out)
    _for_actions(report, markdown.render(report, limit=markdown.SUMMARY_LIMIT, marker=False, title=args.title))
    return _exit_code(report, args.fail_on)


def _comment(args: argparse.Namespace, report: Report, repo: Repo) -> int:
    body = markdown.render(report, title=args.title)
    if args.dry_run:
        sys.stdout.write(body)
        return _exit_code(report, args.fail_on)
    try:
        url = _post(args, repo, body)
        print(f"whatships: comment written{': ' + url if url else ''}", file=sys.stderr)
    except GitHubError as error:
        if not args.allow_failure:
            raise
        # a pull request from a fork has a token that may not write: the report still goes to the job
        prefix = "::warning::" if os.environ.get("GITHUB_ACTIONS") == "true" else "whatships: "
        print(
            f"{prefix}the comment was not written ({error}); the report is in the job summary and below",
            file=sys.stderr,
        )
        sys.stdout.write(plain.render(report))
    _for_actions(report, markdown.render(report, limit=markdown.SUMMARY_LIMIT, marker=False, title=args.title))
    return _exit_code(report, args.fail_on)


def _post(args: argparse.Namespace, repo: Repo, body: str) -> str:
    number = args.pr or (_event().get("pull_request") or {}).get("number")
    if not number:
        found = re.match(r"refs/pull/(\d+)/", os.environ.get("GITHUB_REF", ""))
        number = int(found.group(1)) if found else None
    if not number:
        raise GitHubError("which pull request? Say it with --pr")
    remote = repo.remote_slug()
    slug = args.repository or os.environ.get("GITHUB_REPOSITORY") or (remote[1] if remote else None)
    if not slug:
        raise GitHubError("which repository? Say it with --repository owner/name")
    token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
    if not token:
        raise GitHubError(
            "posting a comment needs a token: set GITHUB_TOKEN (in a workflow, with pull-requests: write)"
        )
    client = GitHub(token, os.environ.get("GITHUB_API_URL", "https://api.github.com"))
    return client.upsert_comment(slug, int(number), body, markdown.MARKER)


if __name__ == "__main__":
    sys.exit(main())
