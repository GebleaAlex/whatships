"""Environment variables the code starts to read with this promotion, or stops reading.

A deploy that needs ``PAYMENTS_API_KEY`` set on production fails in the first request when
nobody set it. The variable is in the diff, if one knows where to look: this looks there.

It is a search for the usual ways of reading the environment in each language, not an
understanding of the program, so it is offered as a list to check and never as a verdict. Two
things keep it from crying wolf: a name counts as new only if nothing in the previous tree
mentions it at all, and test files are left out.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from posixpath import basename

from .config import Config, matches_any
from .gitrepo import FileChange, Repo
from .model import Setting

_NAME = r"([A-Za-z_][A-Za-z0-9_]{0,80})"
_Q = r"""["']"""

# (pattern, has_default): has_default is True, False, or None for "look at what follows the match".
_READS: dict[str, list[tuple[re.Pattern[str], bool | None]]] = {
    "python": [
        (re.compile(rf"os\.environ\[\s*{_Q}{_NAME}{_Q}\s*\]"), False),
        (re.compile(rf"os\.environ\.get\(\s*{_Q}{_NAME}{_Q}\s*([,)])"), None),
        (re.compile(rf"os\.getenv\(\s*{_Q}{_NAME}{_Q}\s*([,)])"), None),
        (re.compile(rf"\benv(?:\.\w+)?\(\s*{_Q}{_NAME}{_Q}\s*([,)])"), None),  # django-environ, environs
        (re.compile(rf"\bconfig\(\s*{_Q}{_NAME}{_Q}\s*([,)])"), None),  # python-decouple
    ],
    "javascript": [
        (re.compile(rf"process\.env\.{_NAME}\b(\s*(?:\?\?|\|\|))?"), None),
        (re.compile(rf"process\.env\[\s*{_Q}{_NAME}{_Q}\s*\](\s*(?:\?\?|\|\|))?"), None),
        (re.compile(rf"import\.meta\.env\.{_NAME}\b(\s*(?:\?\?|\|\|))?"), None),
        (re.compile(rf"Deno\.env\.get\(\s*{_Q}{_NAME}{_Q}\s*\)(\s*(?:\?\?|\|\|))?"), None),
    ],
    "go": [
        (re.compile(rf"os\.Getenv\(\s*\"{_NAME}\""), False),
        (re.compile(rf"os\.LookupEnv\(\s*\"{_NAME}\""), True),
    ],
    "ruby": [
        (re.compile(rf"ENV\[\s*{_Q}{_NAME}{_Q}\s*\]"), False),
        (re.compile(rf"ENV\.fetch\(\s*{_Q}{_NAME}{_Q}\s*([,)])"), None),
    ],
    "rust": [
        (re.compile(rf"env::var(?:_os)?\(\s*\"{_NAME}\""), False),
        (re.compile(rf"\benv!\(\s*\"{_NAME}\""), False),
    ],
    "php": [
        (re.compile(rf"\bgetenv\(\s*{_Q}{_NAME}{_Q}"), False),
        (re.compile(rf"\benv\(\s*{_Q}{_NAME}{_Q}\s*([,)])"), None),
        (re.compile(rf"\$_ENV\[\s*{_Q}{_NAME}{_Q}\s*\]"), False),
    ],
    "jvm": [(re.compile(rf"System\.getenv\(\s*\"{_NAME}\""), False)],
    "dotnet": [(re.compile(rf"Environment\.GetEnvironmentVariable\(\s*\"{_NAME}\""), False)],
}
_LANGUAGE = {
    ".py": "python",
    ".js": "javascript",
    ".jsx": "javascript",
    ".ts": "javascript",
    ".tsx": "javascript",
    ".mjs": "javascript",
    ".cjs": "javascript",
    ".vue": "javascript",
    ".svelte": "javascript",
    ".go": "go",
    ".rb": "ruby",
    ".rs": "rust",
    ".php": "php",
    ".java": "jvm",
    ".kt": "jvm",
    ".scala": "jvm",
    ".cs": "dotnet",
}
_EXAMPLE = re.compile(
    r"^(\.env\.(example|sample|template|dist|defaults)|\.env\.[\w-]+\.(example|sample)|env\.(example|sample)|(example|sample)\.env)$"
)
_ASSIGNMENT = re.compile(r"^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=", re.MULTILINE)
_TESTS = [
    "tests/**",
    "test/**",
    "__tests__/**",
    "spec/**",
    "e2e/**",
    "cypress/**",
    "test_*.py",
    "*_test.py",
    "*_test.go",
    "conftest.py",
    "*.test.*",
    "*.spec.*",
    "*.stories.*",
]
# Set by the system or by every platform, not by the person deploying.
_NOT_SETTINGS = {
    "PATH",
    "HOME",
    "USER",
    "PWD",
    "SHELL",
    "TMP",
    "TEMP",
    "TMPDIR",
    "LANG",
    "TZ",
    "CI",
    "HOSTNAME",
    "TERM",
}
_MOST_FILES = 3000
# What follows a read that makes it a write: `os.environ["X"] = ...`, `process.env.X ||= ...`.
_ASSIGNED = re.compile(r"\s*(?:[+\-*/|&^.]|\?\?|\|\||&&)?=(?![=>~])")
_REMOVED = re.compile(r"\b(?:del|delete|unset)\s*\(?\s*$")


def names_in(text: str, language: str) -> dict[str, bool | None]:
    """The variables ``text`` reads, each with whether the code copes when it is not set."""
    found: dict[str, bool | None] = {}
    for pattern, default in _READS.get(language, []):
        for match in pattern.finditer(text):
            name = match.group(1)
            if _ASSIGNED.match(text, match.end()) or _REMOVED.search(text, max(0, match.start() - 12), match.start()):
                continue  # the program sets or clears the variable here: nobody has to provide it
            if default is None:
                tail = match.group(2) if match.lastindex and match.lastindex >= 2 else None
                copes: bool | None = tail is not None and tail.strip() in (",", "??", "||")
                if language == "python" and tail == ")" and ".get(" in match.group(0):
                    copes = True  # environ.get("X") gives None instead of failing
                elif language == "python" and tail == ")" and "getenv(" in match.group(0):
                    copes = True
            else:
                copes = default
            # read twice, once with a fallback and once without: without counts
            found[name] = copes if name not in found else (found[name] and copes)
    return found


def collect(
    repo: Repo,
    old: str,
    new: str,
    files: list[FileChange],
    config: Config,
    pull_requests_touching: Callable[[str], list[int]] | None = None,
) -> list[Setting]:
    if not config.settings:
        return []
    touching: Callable[[str], list[int]] = pull_requests_touching or (lambda path: [])
    ignored = _NOT_SETTINGS | set(config.settings_ignore)

    examples = [c for c in files if _EXAMPLE.match(basename(c.path))]
    code = [
        c
        for c in files
        if c.status != "D"
        and "." in basename(c.path)
        and "." + c.path.rsplit(".", 1)[1] in _LANGUAGE
        and not matches_any(c.path, _TESTS)
        and not matches_any(c.path, config.ignore)
    ][:_MOST_FILES]
    removed_code = [
        c for c in files if c.status == "D" and "." in basename(c.path) and "." + c.path.rsplit(".", 1)[1] in _LANGUAGE
    ]
    now = repo.read_many(new, [c.path for c in [*code, *examples] if c.status != "D"])
    before = repo.read_many(old, [c.old_path or c.path for c in [*code, *removed_code, *examples] if c.status != "A"])

    added: dict[str, tuple[bool | None, list[str]]] = {}
    removed: dict[str, list[str]] = {}
    for change in [*code, *removed_code]:
        language = _LANGUAGE["." + change.path.rsplit(".", 1)[1]]
        reads_now = names_in(now.get(change.path, ""), language)
        reads_before = names_in(before.get(change.old_path or change.path, ""), language)
        for name, copes in reads_now.items():
            if name not in reads_before and name not in ignored:
                known = added.setdefault(name, (copes, []))
                added[name] = (known[0] and copes if known[1] else copes, [*known[1], change.path])
        for name in reads_before:
            if name not in reads_now and name not in ignored:
                removed.setdefault(name, []).append(change.old_path or change.path)

    documented_now: set[str] = set()
    documented_before: set[str] = set()
    for change in examples:
        documented_now.update(_ASSIGNMENT.findall(now.get(change.path, "")))
        documented_before.update(_ASSIGNMENT.findall(before.get(change.old_path or change.path, "")))
    for name in documented_now - documented_before - ignored:
        added.setdefault(name, (None, []))
    for name in documented_before - documented_now - ignored:
        removed.setdefault(name, [])
    example_paths = [c.path for c in examples]

    # new means new to the repository, not new to one file: moving a read elsewhere is not a setting
    still_there = repo.words_present(new, sorted(removed)) if removed else set()
    already_there = repo.words_present(old, sorted(added)) if added else set()
    settings: list[Setting] = []
    for name in sorted(added):
        if name in already_there:
            continue
        copes, where = added[name]
        pull_requests = sorted({n for path in (where or example_paths) for n in touching(path)})
        settings.append(Setting(name, "added", where[:3], copes, name in documented_now, pull_requests))
    for name in sorted(removed):
        if name in still_there or name in added:
            continue
        pull_requests = sorted({n for path in (removed[name] or example_paths) for n in touching(path)})
        settings.append(Setting(name, "removed", removed[name][:3], None, False, pull_requests))
    return settings
