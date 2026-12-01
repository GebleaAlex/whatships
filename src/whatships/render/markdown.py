"""The report as Markdown, for a pull request comment or a job summary.

A comment has a size limit and a promotion has none, so the report is written at the most detail
that fits: first everything, then less of the routine parts, and what needs attention last to go.
Text that came from commits is escaped: a title must not be able to ping a person or draw a table.
"""

from __future__ import annotations

import re
from collections import defaultdict
from urllib.parse import quote

from ..model import InfraChange, Migration, Report, Signal
from .safe import clean

MARKER = "<!-- whatships:report -->"
GITHUB_LIMIT = 65_000  # a comment may be 65,536 characters; counted here in bytes, which is never more
SUMMARY_LIMIT = 1_000_000  # a job summary may be 1 MiB for one step
_WORD = {"attention": "**Attention:**", "check": "*Check:*", "info": "Note:"}
_ACTION = {
    "add": "add",
    "change": "change",
    "remove": "**remove**",
    "replace": "**replace**",
    "move": "move",
    "import": "import",
    "forget": "forget",
    "read": "read",
}
_FRAMEWORK = {
    "django": "Django",
    "alembic": "Alembic",
    "sql": "SQL",
    "rails": "Rails",
    "script": "migration scripts",
    "other": "other",
}


_INVISIBLE = "\u200b"  # a zero-width space: the text reads the same and means nothing to GitHub


def _escape(value: str) -> str:
    value = value.replace("&", "&amp;")  # an entity (&#64;) would be read after the escaping below
    value = value.replace("\\", "\\\\").replace("|", "\\|").replace("<", "&lt;").replace(">", "&gt;")
    value = re.sub(r"([`*_\[\]~$])", r"\\\1", value)  # $ too: GitHub sets $...$ as mathematics
    value = re.sub(r"@(?=\w)", "@" + _INVISIBLE, value)  # notifies nobody
    value = re.sub(r"#(?=\d)", "#" + _INVISIBLE, value)  # links to no issue, here or in owner/repo#5
    value = re.sub(r"(?i)\bGH-(?=\d)", lambda found: found.group(0) + _INVISIBLE, value)  # nor as GH-5
    # GitHub makes a link of a bare address by itself
    value = re.sub(r"(?i)\b([a-z][a-z0-9+.-]*):(?=//)", lambda found: found.group(0) + _INVISIBLE, value)
    return re.sub(r"(?i)\bwww(?=\.)", lambda found: found.group(0) + _INVISIBLE, value)


def text(value: str | None) -> str:
    """Words from a commit, safe to put in a comment: no mentions, no links, no markup, no table breaks."""
    return _escape(" ".join(clean(value or "").split()))


def code(value: str | None, *, table: bool = False) -> str:
    """``value`` as a code span. In a table cell a pipe splits the cell even inside one, so it is escaped."""
    value = " ".join(clean(value or "").split()).replace("`", "'")
    value = re.sub(
        r"<(?=[A-Za-z/!?])", "<" + _INVISIBLE, value
    )  # inert in a code span; and no tag if it ever leaves one
    if table:
        value = value.replace("\\", "\\\\").replace("|", "\\|")
    return f"`{value}`" if value else ""


def _link(label: str, url: str | None) -> str:
    """A Markdown link, or only its label when the address is not one a link may be made of."""
    if url and re.fullmatch(r"https?://[^\s()<>\[\]\"'`\\]+", url):
        return f"[{label}]({url})"
    return label


def render(report: Report, *, limit: int | None = GITHUB_LIMIT, marker: bool = True, title: str | None = None) -> str:
    for detail in (3, 2, 1, 0):
        out = _render(report, detail, marker, title)
        if limit is None or len(out.encode()) <= limit:
            return out
    cut = out.encode()[: max(0, (limit or 0) - 200)].decode("utf-8", "ignore").rsplit("\n", 1)[0]
    return cut + "\n\n*The report is longer than a comment may be; the rest is in the job output.*\n"


def _render(report: Report, detail: int, marker: bool, title: str | None) -> str:
    lines: list[str] = [MARKER] if marker else []
    lines.append(f"## {text(title) if title else 'What ships'}: {code(report.head)} → {code(report.base)}")
    lines.append("")
    if report.is_empty:
        lines += [_plain(note.message) for note in report.notes] or ["Nothing to promote."]
        return "\n".join(lines) + "\n"
    lines.append(_summary(report))
    lines.append("")
    lines += _attention(report)
    lines += _pull_requests(report, detail)
    lines += _direct(report, detail)
    lines += _migrations(report, detail)
    lines += _infrastructure(report, detail)
    lines += _settings(report, detail)
    lines += _watched(report, detail)
    lines += _behind(report, detail)
    lines.append(
        f"<sub>{report.generated_by} · {report.base_sha[:8]}…{report.head_sha[:8]} · {_count(report.commits, 'commit')}, {_count(report.files_changed, 'file')} changed</sub>"
    )
    return "\n".join(lines) + "\n"


def _count(number: int, noun: str, plural: str | None = None) -> str:
    return f"{number:,} {noun if number == 1 else plural or noun + 's'}"


def _summary(report: Report) -> str:
    parts = [f"**{_count(len(report.pull_requests), 'pull request')}**"]
    if report.direct_commits:
        parts.append(_count(len(report.direct_commits), "commit") + " without one")
    if report.migrations:
        parts.append(f"**{_count(len(report.migrations), 'database migration')}**")
    if report.infrastructure.changes:
        parts.append(f"**{_count(len(report.infrastructure.changes), 'infrastructure change')}**")
    new_settings = [s for s in report.settings if s.action == "added"]
    if new_settings:
        parts.append(f"**{_count(len(new_settings), 'new setting')}**")
    return " · ".join(parts)


def _attention(report: Report) -> list[str]:
    signals = report.signals()
    serious = [(about, s) for about, s in signals if s.level == "attention"]
    checks = sum(1 for _, s in signals if s.level == "check")
    lines: list[str] = []
    if serious:
        lines.append("> [!WARNING]")
        lines.append(f"> **{_count(len(serious), 'thing needs', 'things need')} a look before this is promoted**")
        lines.append(">")
        for about, signal in serious[:25]:
            lines.append(f"> - {code(about)}: {_plain(signal.message)}")
        if len(serious) > 25:
            lines.append(f"> - and {len(serious) - 25} more, below")
        lines.append("")
    elif checks:
        lines += [
            "> [!NOTE]",
            f"> Nothing stands out. {_count(checks, 'point')} below depend{'s' if checks == 1 else ''} on things only you know, such as the size of a table.",
            "",
        ]
    else:
        lines += [
            "> [!TIP]",
            "> Nothing was flagged: no drop, rename or lock was recognised in what could be read.",
            "",
        ]
    for note in report.notes:
        if note.level != "attention":
            lines.append(f"{_WORD[note.level]} {_plain(note.message)}")
            lines.append("")
    return lines


def _fold(summary: str, body: list[str], *, folded: bool) -> list[str]:
    if not folded:
        return [*body, ""]
    return ["<details>", f"<summary>{summary}</summary>", "", *body, "", "</details>", ""]


def _pull_requests(report: Report, detail: int) -> list[str]:
    if not report.pull_requests:
        return []
    most = {3: 300, 2: 150, 1: 60, 0: 0}[detail]
    lines = [f"### Pull requests ({len(report.pull_requests)})", ""]
    if most == 0:
        return [*lines, "Listed in the job output.", ""]
    rows = ["| | Pull request | By | Where | Carries |", "|---|---|---|---|---|"]
    for pull_request in report.pull_requests[:most]:
        number = _link(f"#{pull_request.number}", pull_request.url)
        title = text(pull_request.title)
        if pull_request.reverted_by is not None:
            title = f"~~{title}~~ (reverted by #{pull_request.reverted_by})"
        if pull_request.inside is not None:
            title = f"↳ {title}"
        tickets = " ".join(_ticket(report, t) for t in pull_request.tickets[:3])
        labels = " ".join(code(label, table=True) for label in pull_request.labels[:4]) if detail >= 2 else ""
        title = " ".join(part for part in (title, tickets, labels) if part)
        where = ", ".join(text(a) for a in pull_request.areas[:3]) + (" …" if len(pull_request.areas) > 3 else "")
        rows.append(
            f"| {number} | {title} | {text(pull_request.author)} | {where} | {', '.join(pull_request.touches)} |"
        )
    if len(report.pull_requests) > most:
        rows.append(f"| | and {len(report.pull_requests) - most} more | | | |")
    return [*lines, *_fold(f"{len(report.pull_requests)} pull requests", rows, folded=len(report.pull_requests) > 40)]


def _ticket(report: Report, ticket: str) -> str:
    if report.ticket_url:
        return _link(text(ticket), report.ticket_url.replace("{ticket}", quote(ticket, safe="")))
    return text(ticket)


def _direct(report: Report, detail: int) -> list[str]:
    if not report.direct_commits:
        return []
    most = {3: 100, 2: 40, 1: 15, 0: 5}[detail]
    lines = [f"### Without a pull request ({len(report.direct_commits)})", ""]
    for commit in report.direct_commits[:most]:
        found = f" (part of #{commit.pull_request})" if commit.pull_request else ""
        carries = f" — {', '.join(commit.touches)}" if commit.touches else ""
        lines.append(f"- {code(commit.sha[:8])} {text(commit.subject)} · {text(commit.author)}{found}{carries}")
    if len(report.direct_commits) > most:
        lines.append(f"- and {len(report.direct_commits) - most} more")
    return [*lines, ""]


def _signal_lines(signals: list[Signal], indent: str, detail: int) -> list[str]:
    shown = [s for s in signals if detail >= 2 or s.level != "info"]
    return [f"{indent}- {_WORD[s.level]} {_plain(s.message)}" for s in shown]


def _migrations(report: Report, detail: int) -> list[str]:
    if not report.migrations:
        return []
    lines = [f"### Database migrations ({len(report.migrations)})", ""]
    groups: dict[tuple[str, str], list[Migration]] = defaultdict(list)
    for migration in report.migrations:
        groups[(migration.framework, migration.app or "")].append(migration)
    most = {3: 400, 2: 120, 1: 40, 0: 0}[detail]
    shown = 0
    for (framework, app), listed in groups.items():
        lines.append(f"**{text(app) or 'migrations'}** ({_FRAMEWORK.get(framework, framework)})")
        lines.append("")
        for migration in listed:
            if shown >= most and migration.level != "attention":
                continue
            shown += 1
            origin = " · " + ", ".join(f"#{n}" for n in migration.pull_requests) if migration.pull_requests else ""
            status = "" if migration.status == "added" else f" ({migration.status})"
            lines.append(f"- {code(migration.name)}{status}{origin}")
            lines += _signal_lines(migration.signals, "  ", detail)
            operations = migration.operations if detail >= 3 else [o for o in migration.operations if o.signals]
            for operation in operations[: 40 if detail >= 3 else 15]:
                lines.append(f"  - {_plain(operation.summary)}")
                lines += _signal_lines(operation.signals, "    ", detail)
            hidden = len(migration.operations) - len(operations[: 40 if detail >= 3 else 15])
            if hidden > 0:
                lines.append(
                    f"  - and {_count(hidden, 'routine operation')}" if detail < 3 else f"  - and {hidden} more"
                )
        lines.append("")
    if shown < len(report.migrations):
        lines += [
            f"*{len(report.migrations) - shown} more migrations without anything to flag are in the job output.*",
            "",
        ]
    return lines


def _plain(summary: str) -> str:
    """A sentence written by whatships: its code spans are kept, everything between them is escaped."""
    parts = re.split(r"(`[^`\n]*`)", " ".join(clean(summary).split()))
    return "".join(
        code(part[1:-1]) if part.startswith("`") and len(part) > 1 and part.endswith("`") else _escape(part)
        for part in parts
    )


def _infrastructure(report: Report, detail: int) -> list[str]:
    infrastructure = report.infrastructure
    if not infrastructure.changes and not infrastructure.notes and not infrastructure.other_files:
        return []
    source = (
        "from a Terraform plan"
        if infrastructure.source == "plan"
        else "read from the files; a plan would say what an apply does"
    )
    lines = [f"### Infrastructure ({len(infrastructure.changes)})", "", f"*Terraform, {source}.*", ""]
    lines += [f"{_WORD[note.level]} {_plain(note.message)}" for note in infrastructure.notes]
    groups: dict[str, list[InfraChange]] = defaultdict(list)
    for change in infrastructure.changes:
        groups[change.module].append(change)
    most_attributes = {3: 12, 2: 5, 1: 0, 0: 0}[detail]
    most = {3: 400, 2: 150, 1: 50, 0: 0}[detail]
    shown = 0
    for module, listed in groups.items():
        lines += [f"**{text(module)}**", ""]
        for change in listed:
            if shown >= most and change.level != "attention":
                continue
            shown += 1
            origin = " · " + ", ".join(f"#{n}" for n in change.pull_requests) if change.pull_requests else ""
            lines.append(f"- {_ACTION.get(change.action, change.action)} {code(change.address)}{origin}")
            lines += _signal_lines(change.signals, "  ", detail)
            if change.action in ("change", "replace", "move") or detail >= 3:
                for attribute in change.attributes[:most_attributes]:
                    if attribute.before is None and attribute.after is None:
                        lines.append(f"  - {text(attribute.path)}")
                    elif change.action in ("add", "import"):
                        lines.append(f"  - {code(attribute.path)} = {code(attribute.after)}")
                    else:
                        lines.append(
                            f"  - {code(attribute.path)}: {code(attribute.before) or '(unset)'} → {code(attribute.after) or '(unset)'}"
                        )
                if len(change.attributes) > most_attributes and most_attributes:
                    lines.append(f"  - and {len(change.attributes) - most_attributes} more attributes")
        lines.append("")
    if shown < len(infrastructure.changes):
        lines += [f"*{len(infrastructure.changes) - shown} more changes are in the job output.*", ""]
    if infrastructure.other_files and detail >= 1:
        lines += ["Also changed, not read: " + ", ".join(code(p) for p in infrastructure.other_files[:20]), ""]
    return lines


def _settings(report: Report, detail: int) -> list[str]:
    if not report.settings:
        return []
    added = [s for s in report.settings if s.action == "added"]
    removed = [s for s in report.settings if s.action == "removed"]
    lines = [f"### Settings ({len(report.settings)})", ""]
    if added:
        lines += ["Environment variables the code now reads. Found by pattern, so read it as a list to check:", ""]
        for setting in added[: {3: 100, 2: 60, 1: 25, 0: 10}[detail]]:
            facts = []
            if setting.has_default is False:
                facts.append("**no fallback in the code**")
            elif setting.has_default:
                facts.append("has a fallback")
            if setting.where and detail >= 2:
                facts.append("in " + ", ".join(code(p) for p in setting.where[:2]))
            if setting.pull_requests:
                facts.append(", ".join(f"#{n}" for n in setting.pull_requests[:3]))
            if not setting.where:
                facts.append("added to the example env file")
            lines.append(f"- {code(setting.name)}" + (" · " + " · ".join(facts) if facts else ""))
        lines.append("")
    if removed and detail >= 1:
        lines += [
            "No longer read: " + ", ".join(code(s.name) for s in removed[:40]) + (" …" if len(removed) > 40 else ""),
            "",
        ]
    return lines


def _watched(report: Report, detail: int) -> list[str]:
    if not report.watched or detail == 0:
        return []
    lines = ["### Also changed", ""]
    most = {3: 25, 2: 10, 1: 4}[detail]
    for group in report.watched:
        files = ", ".join(code(path) for path in group.files[:most])
        more = f" and {len(group.files) - most} more" if len(group.files) > most else ""
        lines.append(f"- **{text(group.name)}:** {files}{more}")
    return [*lines, ""]


def _behind(report: Report, detail: int) -> list[str]:
    if not report.behind or detail == 0:
        return []
    lines = [f"### On {code(report.base)} and not on {code(report.head)}", ""]
    for commit in report.behind[: {3: 30, 2: 15, 1: 5}[detail]]:
        lines.append(f"- {code(commit.short)} {text(commit.subject)} · {text(commit.author)}")
    return [*lines, ""]
