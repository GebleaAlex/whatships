"""The report for a terminal: the same content as the comment, without the markup."""

from __future__ import annotations

import re
from collections import defaultdict

from ..model import Report, Signal
from .safe import scrubbed

_COLOURS = {"attention": "\x1b[1;31m", "check": "\x1b[33m", "info": "\x1b[2m", "title": "\x1b[1m", "dim": "\x1b[2m"}
_RESET = "\x1b[0m"
_MARK = {"attention": "!!", "check": " ?", "info": "  "}


def _no_commands(out: str) -> str:
    """A CI log reads a line that starts with ``::`` as a command to the runner: none of ours does."""
    return re.sub(r"(?m)^(\s*)::", r"\1: :", out)


def _count(number: int, noun: str) -> str:
    return f"{number:,} {noun}{'' if number == 1 else 's'}"


def render(report: Report, *, colour: bool = False) -> str:
    report = scrubbed(report)  # nothing from a commit may move the cursor or reorder a line

    def paint(kind: str, value: str) -> str:
        return f"{_COLOURS[kind]}{value}{_RESET}" if colour else value

    def signal_lines(signals: list[Signal], indent: str) -> list[str]:
        return [f"{indent}{paint(s.level, _MARK[s.level])} {s.message}" for s in signals]

    def heading(value: str) -> list[str]:
        return ["", paint("title", value)]

    lines = [paint("title", f"What ships: {report.head} -> {report.base}")]
    if report.is_empty:
        lines += [note.message for note in report.notes] or ["Nothing to promote."]
        return _no_commands("\n".join(lines) + "\n")
    counts = [_count(len(report.pull_requests), "pull request")]
    if report.direct_commits:
        counts.append(_count(len(report.direct_commits), "commit") + " without one")
    counts.append(_count(len(report.migrations), "migration"))
    counts.append(_count(len(report.infrastructure.changes), "infrastructure change"))
    counts.append(_count(sum(1 for s in report.settings if s.action == "added"), "new setting"))
    lines.append(", ".join(counts))

    signals = report.signals()
    serious = [(about, s) for about, s in signals if s.level == "attention"]
    if serious:
        lines += heading(f"Needs a look before promoting ({len(serious)})")
        lines += [f"  {paint('attention', '!!')} {about}: {s.message}" for about, s in serious]
    for note in report.notes:
        if note.level != "attention":
            lines.append(f"{paint(note.level, _MARK[note.level])} {note.message}")

    if report.pull_requests:
        lines += heading(f"Pull requests ({len(report.pull_requests)})")
        for pull_request in report.pull_requests:
            extra = f"  [{', '.join(pull_request.touches)}]" if pull_request.touches else ""
            reverted = f"  (reverted by #{pull_request.reverted_by})" if pull_request.reverted_by is not None else ""
            nested = "  " if pull_request.inside is not None else ""
            where = paint("dim", f"  {pull_request.author or '?'} · {', '.join(pull_request.areas[:3])}")
            lines.append(f"  {nested}#{pull_request.number:<6} {pull_request.title}{reverted}{extra}{where}")
    if report.direct_commits:
        lines += heading(f"Without a pull request ({len(report.direct_commits)})")
        for commit in report.direct_commits:
            lines.append(f"  {commit.sha[:8]} {commit.subject}" + paint("dim", f"  {commit.author}"))

    if report.migrations:
        lines += heading(f"Database migrations ({len(report.migrations)})")
        groups = defaultdict(list)
        for migration in report.migrations:
            groups[(migration.framework, migration.app or "")].append(migration)
        for (framework, app), listed in groups.items():
            lines.append(f"  {app or 'migrations'} ({framework})")
            for migration in listed:
                origin = "  " + ", ".join(f"#{n}" for n in migration.pull_requests) if migration.pull_requests else ""
                status = "" if migration.status == "added" else f" ({migration.status})"
                lines.append(f"    {migration.name}{status}{paint('dim', origin)}")
                lines += signal_lines(migration.signals, "      ")
                for operation in migration.operations:
                    lines.append(f"      - {operation.summary.replace('`', '')}")
                    lines += signal_lines(operation.signals, "        ")

    infrastructure = report.infrastructure
    if infrastructure.changes or infrastructure.notes:
        source = "from a plan" if infrastructure.source == "plan" else "from the files"
        lines += heading(f"Infrastructure ({len(infrastructure.changes)}, {source})")
        lines += signal_lines(infrastructure.notes, "  ")
        module = None
        for change in infrastructure.changes:
            if change.module != module:
                module = change.module
                lines.append(f"  {module}")
            lines.append(f"    {change.action:<8}{change.address}")
            lines += signal_lines(change.signals, "      ")
            if change.action in ("change", "replace", "move"):
                for attribute in change.attributes[:12]:
                    lines.append(
                        paint(
                            "dim",
                            f"      {attribute.path}: {attribute.before or '(unset)'} -> {attribute.after or '(unset)'}",
                        )
                    )

    if report.settings:
        lines += heading(f"Settings ({len(report.settings)})")
        for setting in report.settings:
            if setting.action == "added":
                fallback = (
                    "no fallback" if setting.has_default is False else "has a fallback" if setting.has_default else ""
                )
                where = ", ".join(setting.where[:2]) or "example env file"
                lines.append(f"  + {setting.name}" + paint("dim", f"  {fallback}  {where}".rstrip()))
            else:
                lines.append(f"  - {setting.name}" + paint("dim", "  no longer read"))

    if report.watched:
        lines += heading("Also changed")
        for group in report.watched:
            more = f" and {len(group.files) - 8} more" if len(group.files) > 8 else ""
            lines.append(f"  {group.name}: {', '.join(group.files[:8])}{more}")
    if report.behind:
        lines += heading(f"On {report.base} and not on {report.head}")
        lines += [f"  {commit.short} {commit.subject}" for commit in report.behind]
    lines.append("")
    lines.append(
        paint(
            "dim",
            f"{report.generated_by} · {report.base_sha[:8]}..{report.head_sha[:8]} · {report.commits} commits, {report.files_changed} files",
        )
    )
    return _no_commands("\n".join(lines) + "\n")
