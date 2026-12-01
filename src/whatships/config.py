"""What a team can say about its own repository, in ``.whatships.toml`` or ``[tool.whatships]``.

Everything has a default that suits a repository nobody configured. The file is for what cannot
be guessed: which branch is production, where the tickets live, what a part of the code is called.
"""

from __future__ import annotations

import re
import tomllib
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Any

FILE_NAMES = (".whatships.toml", "whatships.toml")

# Branches that live for ever. A merge from one of them is a promotion (develop into stage), not a
# change of its own; what counts is the pull requests it carries.
LONG_LIVED = (
    "main",
    "master",
    "trunk",
    "develop",
    "development",
    "dev",
    "stage",
    "staging",
    "preprod",
    "pre-prod",
    "qa",
    "uat",
    "test",
    "release",
    "release/*",
    "releases/*",
    "prod",
    "production",
    "live",
)

# Directories that only group other directories: the part of the code is one level further down.
_GROUPING = {"apps", "packages", "services", "libs", "modules", "src", "crates", "internal", "cmd", "pkg", "plugins"}

WATCH = {
    "Dependencies": [
        "requirements*.txt",
        "requirements/*.txt",
        "pyproject.toml",
        "poetry.lock",
        "uv.lock",
        "Pipfile",
        "Pipfile.lock",
        "package.json",
        "package-lock.json",
        "pnpm-lock.yaml",
        "yarn.lock",
        "go.mod",
        "go.sum",
        "Cargo.toml",
        "Cargo.lock",
        "Gemfile",
        "Gemfile.lock",
        "composer.json",
        "composer.lock",
        "pom.xml",
        "build.gradle",
        "build.gradle.kts",
    ],
    "Pipelines": [
        ".github/workflows/**",
        ".gitlab-ci.yml",
        ".gitlab/ci/**",
        "Jenkinsfile",
        "azure-pipelines.yml",
        ".circleci/**",
        "bitbucket-pipelines.yml",
    ],
    "Containers and deployment": [
        "Dockerfile",
        "Dockerfile.*",
        "*.Dockerfile",
        "docker-compose*.yml",
        "docker-compose*.yaml",
        "compose*.yaml",
        "Chart.yaml",
        "values*.yaml",
        "kustomization.yaml",
        "k8s/**",
        "kubernetes/**",
        "helm/**",
        "charts/**",
        "deploy/**",
        "Procfile",
    ],
}


class ConfigError(ValueError):
    """The configuration file says something that cannot be meant; the message names the key."""


@dataclass(slots=True)
class Config:
    base: str | None = None  # the production branch
    head: str | None = None  # the branch being promoted
    long_lived: tuple[str, ...] = LONG_LIVED
    ticket_pattern: str = r"\b[A-Z][A-Z0-9]{1,9}-\d+\b"
    ticket_url: str | None = None  # "https://example.atlassian.net/browse/{ticket}"
    areas: dict[str, list[str]] = field(default_factory=dict)
    migration_paths: list[str] = field(default_factory=list)  # more places to look, as globs
    migration_ignore: list[str] = field(default_factory=list)
    terraform_paths: list[str] = field(default_factory=list)  # only these directories, when given
    terraform_ignore: list[str] = field(default_factory=list)
    settings: bool = True
    settings_ignore: list[str] = field(default_factory=list)
    watch: dict[str, list[str]] = field(default_factory=lambda: {k: list(v) for k, v in WATCH.items()})
    ignore: list[str] = field(default_factory=list)  # files that never matter: generated code, snapshots

    def is_long_lived(self, branch: str | None) -> bool:
        """Whether ``branch`` is one that lives for ever. The whole name counts: ``fix/test`` is not ``test``."""
        return branch is not None and any(matches(branch, "/" + pattern.lstrip("/")) for pattern in self.long_lived)

    def area_of(self, path: str) -> str:
        for name, patterns in self.areas.items():
            if any(matches(path, pattern) for pattern in patterns):
                return name
        parts = path.split("/")
        if len(parts) == 1:
            return "(top level)"
        if parts[0] in _GROUPING and len(parts) > 2:
            return f"{parts[0]}/{parts[1]}"
        return parts[0]

    def tickets_in(self, *texts: str | None) -> list[str]:
        found: dict[str, None] = {}
        for text in texts:
            for ticket in re.finditer(self.ticket_pattern, text or ""):
                if ticket.group(0):  # the whole match, whatever groups the pattern has
                    found.setdefault(ticket.group(0), None)
        return list(found)


def load(root: Path, text: str | None = None) -> Config:
    """The configuration of the repository at ``root``, or the defaults when it has none.

    ``text`` is the content of a configuration file read some other way (from a commit).
    """
    data: dict[str, Any] = {}
    source = "configuration"
    if text is not None:
        data = _parse(text, source)
    else:
        for name in FILE_NAMES:
            if (root / name).is_file():
                source = name
                data = _parse(_read(root / name), source)
                break
        else:
            project = root / "pyproject.toml"
            if project.is_file():
                source = "pyproject.toml [tool.whatships]"
                tool = _parse(_read(project), source).get("tool", {})
                data = tool.get("whatships", {}) if isinstance(tool, dict) else {}
    return _build(data, source)


def _read(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeDecodeError) as error:
        raise ConfigError(
            f"cannot read {path.name}: {getattr(error, 'strerror', None) or 'it is not UTF-8 text'}"
        ) from error


def _parse(text: str, source: str) -> dict[str, Any]:
    try:
        return tomllib.loads(text)
    except (tomllib.TOMLDecodeError, RecursionError) as error:
        raise ConfigError(f"{source} is not valid TOML: {error}") from error


def _build(data: dict[str, Any], source: str) -> Config:
    config = Config()
    known = {"base", "head", "long_lived", "ticket_pattern", "ticket_url", "areas", "ignore"}
    known |= {"migrations", "terraform", "settings", "watch"}
    unknown = sorted(set(data) - known)
    if unknown:
        raise ConfigError(f"{source}: unknown key {unknown[0]!r}; the keys are {', '.join(sorted(known))}")

    def text(key: str, table: dict[str, Any] = data) -> str | None:
        value = table.get(key)
        if value is not None and not isinstance(value, str):
            raise ConfigError(f"{source}: {key} must be text")
        return value

    def texts(key: str, table: dict[str, Any] = data, name: str | None = None) -> list[str] | None:
        value = table.get(key)
        if value is None:
            return None
        if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
            raise ConfigError(f"{source}: {name or key} must be a list of text")
        return list(value)

    def groups(key: str) -> dict[str, list[str]] | None:
        value = data.get(key)
        if value is None:
            return None
        if not isinstance(value, dict):
            raise ConfigError(f"{source}: {key} must be a table of name = [patterns]")
        return {str(name): texts(name, value, f"{key}.{name}") or [] for name in value}

    def table(key: str) -> dict[str, Any]:
        value = data.get(key, {})
        if isinstance(value, bool) and key == "settings":
            return {"enabled": value}
        if not isinstance(value, dict):
            raise ConfigError(f"{source}: {key} must be a table")
        return value

    config.base, config.head = text("base"), text("head")
    if (long_lived := texts("long_lived")) is not None:
        config.long_lived = tuple(long_lived)
    if (pattern := text("ticket_pattern")) is not None:
        try:
            re.compile(pattern)
        except re.error as error:
            raise ConfigError(f"{source}: ticket_pattern is not a valid regular expression: {error}") from error
        config.ticket_pattern = pattern
    config.ticket_url = text("ticket_url")
    if config.ticket_url is not None and "{ticket}" not in config.ticket_url:
        raise ConfigError(f"{source}: ticket_url must contain {{ticket}}, where the ticket goes")
    config.areas = groups("areas") or {}
    config.ignore = texts("ignore") or []
    migrations, terraform, settings = table("migrations"), table("terraform"), table("settings")
    config.migration_paths = texts("paths", migrations, "migrations.paths") or []
    config.migration_ignore = texts("ignore", migrations, "migrations.ignore") or []
    config.terraform_paths = texts("paths", terraform, "terraform.paths") or []
    config.terraform_ignore = texts("ignore", terraform, "terraform.ignore") or []
    enabled = settings.get("enabled", True)
    if not isinstance(enabled, bool):
        raise ConfigError(f"{source}: settings.enabled must be true or false")
    config.settings = enabled
    config.settings_ignore = texts("ignore", settings, "settings.ignore") or []
    if (watch := groups("watch")) is not None:
        # a group given empty is switched off; a new name is added; the rest keep their defaults
        merged = {**config.watch, **watch}
        config.watch = {name: patterns for name, patterns in merged.items() if patterns}
    return config


@lru_cache(maxsize=4096)
def _compiled(pattern: str) -> re.Pattern[str]:
    """A glob as a regular expression: ``*`` stays inside a directory, ``**`` crosses them."""
    anchored = "/" in pattern.rstrip("/")
    pattern = pattern.lstrip("/")
    if pattern.endswith("/"):
        pattern += "**"
    out, index = [], 0
    while index < len(pattern):
        char = pattern[index]
        if pattern.startswith("**/", index):
            out.append("(?:.*/)?")
            index += 3
        elif pattern.startswith("**", index):
            out.append(".*")
            index += 2
        elif char == "*":
            out.append("[^/]*")
            index += 1
        elif char == "?":
            out.append("[^/]")
            index += 1
        else:
            out.append(re.escape(char))
            index += 1
    # a pattern without a directory in it names a file wherever it is, as in .gitignore
    return re.compile(("" if anchored else "(?:.*/)?") + "".join(out) + r"\Z")


def matches(path: str, pattern: str) -> bool:
    return _compiled(pattern).match(path) is not None


def matches_any(path: str, patterns: list[str] | tuple[str, ...]) -> bool:
    return any(matches(path, pattern) for pattern in patterns)
