"""The report as a Slack message (Block Kit): the summary and what needs attention, not the lists.

whatships prints the payload; sending it is one ``curl`` to a webhook the team already has.
"""

from __future__ import annotations

from typing import Any

from ..model import Report
from .safe import one_line


def _escape(value: str) -> str:
    """Text for a mrkdwn field: ``<!channel>`` and ``<@U123>`` are instructions to Slack unless escaped."""
    return one_line(value).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def render(report: Report, *, link: str | None = None) -> dict[str, Any]:
    plain_title = one_line(f"What ships: {report.head} → {report.base}")
    title = _escape(plain_title)  # the top-level text of a message is mrkdwn too
    if report.is_empty:
        return {"text": f"{title}: nothing to promote."}
    new_settings = sum(1 for s in report.settings if s.action == "added")
    counts = [f"*{len(report.pull_requests)}* pull requests"]
    if report.direct_commits:
        counts.append(f"*{len(report.direct_commits)}* commits without one")
    counts += [
        f"*{len(report.migrations)}* migrations",
        f"*{len(report.infrastructure.changes)}* infrastructure changes",
        f"*{new_settings}* new settings",
    ]
    serious = [(about, s) for about, s in report.signals() if s.level == "attention"]
    blocks: list[dict[str, Any]] = [
        {"type": "header", "text": {"type": "plain_text", "text": plain_title[:150]}},
        {"type": "section", "text": {"type": "mrkdwn", "text": " · ".join(counts)}},
    ]
    if serious:
        listed = "\n".join(
            f"• `{_escape(about).replace('`', chr(39))}`: {_escape(s.message)}" for about, s in serious[:8]
        )
        if len(serious) > 8:
            listed += f"\n• and {len(serious) - 8} more"
        heading = f":warning: *{len(serious)} thing{'s' if len(serious) != 1 else ''} to look at before promoting*"
        blocks.append({"type": "section", "text": {"type": "mrkdwn", "text": f"{heading}\n{listed}"[:2900]}})
    else:
        blocks.append(
            {
                "type": "section",
                "text": {
                    "type": "mrkdwn",
                    "text": "Nothing was flagged: no drop, rename or lock was recognised in what could be read.",
                },
            }
        )
    footer = f"{report.generated_by} · {report.base_sha[:8]}…{report.head_sha[:8]}"
    if link:
        footer = f"<{link}|Full report> · {footer}"
    blocks.append({"type": "context", "elements": [{"type": "mrkdwn", "text": footer}]})
    summary = f"{title}: {len(report.pull_requests)} pull requests, {len(report.migrations)} migrations" + (
        f", {len(serious)} to look at" if serious else ""
    )
    return {"text": summary, "blocks": blocks}
