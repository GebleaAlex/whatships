"""The database migrations a promotion carries: which files, what each does, what to watch for."""

from __future__ import annotations

import re
from collections import defaultdict
from posixpath import basename, dirname

from ..config import Config, matches_any
from ..gitrepo import MAX_BLOB, FileChange, Repo
from ..model import Level, Migration, Operation, Signal
from . import alembic, django, sql

_STATUS = {"A": "added", "M": "modified", "D": "deleted", "R": "renamed", "T": "modified"}
_SQL_DIRECTORIES = {"migrations", "migration", "migrate", "flyway", "dbmate", "changesets", "db-migrations"}
_FLYWAY = re.compile(r"^[VR]\d*(?:[._]\d+)*__.+\.sql$")
_FLYWAY_UNDO = re.compile(r"^U\d+(?:[._]\d+)*__.+\.sql$")
_FLYWAY_REPEATABLE = re.compile(r"^R__.+\.sql$")
_SCRIPT = (".js", ".ts", ".cjs", ".mjs", ".rb")
_MOST_OPERATIONS = 60  # a data load written as ten thousand INSERTs is one line, not ten thousand

# What the script-based tools call their operations: enough to name the risky ones without a parser.
_SCRIPT_CALLS: list[tuple[re.Pattern[str], Level, str, str]] = [
    (
        re.compile(r"\b(?:drop_table|drop_join_table|dropTable(?:IfExists)?)\b\s*\(?\s*:?['\"]?(\w+)?"),
        "attention",
        "drops-table",
        "Drop table",
    ),
    (
        re.compile(r"\b(?:dropAllTables|dropSchema|dropDatabase|dropAllSchemas)\b"),
        "attention",
        "drops-table",
        "Drop tables",
    ),
    (
        re.compile(
            r"\b(?:remove_columns?|remove_references?|remove_belongs_to|remove_timestamps|dropColumns?|removeColumn)\b"
            r"|\bt\.remove(?:_references?|_belongs_to|_timestamps)?\b"
        ),
        "attention",
        "drops-column",
        "Drop a column",
    ),
    (re.compile(r"\b(?:rename_column|renameColumn)\b|\bt\.rename\b"), "attention", "renames-column", "Rename a column"),
    (re.compile(r"\b(?:rename_table|renameTable)\b"), "attention", "renames-table", "Rename a table"),
    (
        re.compile(r"\badd_column\b[^\n]*\bnull:\s*false\b(?![^\n]*\bdefault:)"),
        "attention",
        "not-null-no-default",
        "Add a NOT NULL column without a default",
    ),
    (
        re.compile(r"\b(?:change_column|changeColumn)\b(?!_default|_null|_comment)|\bt\.change\b(?!_default|_null)"),
        "check",
        "changes-type",
        "Change a column's type",
    ),
    (re.compile(r"\bchange_column_null\b.*\bfalse\b"), "check", "sets-not-null", "Set a column NOT NULL"),
    (re.compile(r"\badd_index\b(?!.*algorithm:\s*:concurrently)|\baddIndex\b"), "check", "index-build", "Add an index"),
    (
        re.compile(r"\b(?:add_foreign_key|addConstraint|add_check_constraint)\b"),
        "check",
        "constraint-build",
        "Add a constraint",
    ),
    (
        re.compile(r"\b(?:execute|raw|queryInterface\.sequelize\.query|query)\s*\(?\s*[<'\"`]"),
        "check",
        "raw-sql",
        "Run SQL written by hand",
    ),
]
_SCRIPT_MESSAGES = {
    "drops-table": "Drops a table with its data.",
    "drops-column": "Drops a column with its data; production code that still reads it fails.",
    "renames-column": "Renames a column; code still running against the old name fails.",
    "renames-table": "Renames a table; code still running against the old name fails.",
    "not-null-no-default": "A NOT NULL column without a default: on PostgreSQL the migration fails if the table has rows.",
    "changes-type": "Changing a column's type may rewrite the table and lock it while it does.",
    "sets-not-null": "Scans the table under a lock, and fails if a NULL exists.",
    "index-build": "On PostgreSQL, building an index blocks writes to the table until it is done, unless it is concurrent.",
    "constraint-build": "Checks every existing row under a lock, and fails if one breaks the rule.",
    "raw-sql": "Runs SQL written by hand: open the migration to see what it does.",
}
_JS_DIRECTION = re.compile(
    r"\b(?:exports|module\.exports)\.(up|down)\b|\bfunction\s+(up|down)\b|\b(?:async\s+)?(up|down)\s*(?:\(|:|=)"
)


def framework_of(path: str, config: Config) -> str | None:
    """Which kind of migration ``path`` is by its name and place, or ``None`` when it is not one."""
    if matches_any(path, config.migration_ignore) or matches_any(path, config.ignore):
        return None
    name, parts = basename(path), path.split("/")[:-1]
    lowered = {part.lower() for part in parts}
    if name.endswith(".py") and name != "__init__.py":
        if "migrations" in parts and parts[-1] == "migrations":
            return "django"  # confirmed or corrected once the file is read
        if "versions" in parts:
            return "alembic"
    if name.endswith(".sql"):
        if _FLYWAY_UNDO.match(name) or name.endswith(".down.sql"):
            return None  # the way back is not what ships
        if _FLYWAY.match(name) or name.endswith(".up.sql") or lowered & _SQL_DIRECTORIES:
            return "sql"
    if name.endswith(_SCRIPT) and (lowered & {"migrations", "migrate"}) and not name.startswith("index."):
        return "rails" if name.endswith(".rb") else "script"
    if matches_any(path, config.migration_paths):
        return "sql" if name.endswith(".sql") else "django" if name.endswith(".py") else "other"
    return None


def collect(repo: Repo, old: str, new: str, files: list[FileChange], config: Config) -> list[Migration]:
    """Every migration among ``files``, the changes between the trees ``old`` and ``new``."""
    candidates = [(change, kind) for change in files if (kind := framework_of(change.path, config)) is not None]
    if not candidates:
        return []
    now = repo.read_many(new, [c.path for c, _ in candidates if c.status != "D"])
    before = repo.read_many(old, [c.old_path or c.path for c, _ in candidates if c.status in "MDRT"])

    found: list[Migration] = []
    sql_tables: dict[str, set[str]] = defaultdict(set)  # tables created so far, per directory
    # so a file sees the tables made by the files before it, in the order they run: V9 before V10
    candidates.sort(key=lambda pair: _natural(pair[0].path))
    django_apps: dict[str, list[FileChange]] = defaultdict(list)
    alembic_directories: dict[str, list[FileChange]] = defaultdict(list)
    for change, kind in candidates:
        text = now.get(change.path) if change.status != "D" else before.get(change.old_path or change.path)
        if text is None:
            if change.status != "D":  # binary, or too large to read: listed, and said to be unread
                found.append(_unread_file(change, kind))
            continue
        if kind in ("django", "alembic") and alembic.looks_like(text):
            alembic_directories[dirname(change.path)].append(change)
        elif kind in ("django", "alembic"):
            if django.parse(text) is not None:
                django_apps[dirname(change.path)].append(change)
            elif change.status != "D" and django.syntax_error(text):
                found.append(_unparsed(change, kind))
            # else a helper module that happens to live beside the migrations
        elif kind == "sql":
            found.append(_sql_file(change, text, sql_tables[dirname(change.path)]))
        else:
            found.append(_script(change, text, kind))
    for directory, changed in django_apps.items():
        found += _django_app(repo, old, new, directory, changed, now, before)
    for directory, changed in alembic_directories.items():
        found += _alembic_directory(repo, old, new, directory, changed, now, before)
    for migration in found:
        if len(migration.operations) > _MOST_OPERATIONS:
            extra = len(migration.operations) - _MOST_OPERATIONS
            kept = migration.operations[:_MOST_OPERATIONS]
            signals = [s for o in migration.operations[_MOST_OPERATIONS:] for s in o.signals if s.level != "info"]
            migration.operations = [*kept, Operation("more", f"and {extra} more statements", signals)]
    return sorted(found, key=lambda m: (m.framework, m.app or "", _natural(m.path)))


def _natural(path: str) -> list[tuple[int, int | str]]:
    """A sort key that reads the numbers in a name as numbers: ``V9__x`` comes before ``V10__y``."""
    return [(0, int(part)) if part.isdigit() else (1, part) for part in re.split(r"(\d+)", path) if part]


def _unread_file(change: FileChange, kind: str) -> Migration:
    migration = _base(change, kind if kind != "django" else "other", dirname(change.path) or None)
    message = (
        f"Could not be read: it is not text, or it is larger than {MAX_BLOB // 1_000_000} MB. "
        "What it does is not in this report: open the migration."
    )
    migration.signals.append(Signal("check", "unread-migration", message))
    return migration


def _base(change: FileChange, framework: str, app: str | None) -> Migration:
    name = basename(change.path).rsplit(".", 1)[0]
    return Migration(change.path, framework, _STATUS.get(change.status, "modified"), app=app, name=name)  # type: ignore[arg-type]


def _edited(base_name: str) -> Signal:
    message = (
        "This migration existed before and its content changed. A database that already applied it, "
        f"production included, never runs the new version: check what {base_name} has."
    )
    return Signal("attention", "edited-applied-migration", message)


def _unparsed(change: FileChange, kind: str) -> Migration:
    """A migration that is not Python this interpreter can parse: listed, and said to be unread."""
    directory = dirname(change.path)
    app = basename(dirname(directory)) if basename(directory) == "migrations" else directory
    migration = _base(change, kind, app)
    message = (
        "Could not be parsed (a syntax error, or syntax newer than the Python running whatships), "
        "so what it does is not in this report: open the migration."
    )
    migration.signals.append(Signal("check", "unread-migration", message))
    return migration


def _sql_file(change: FileChange, text: str, new_tables: set[str]) -> Migration:
    migration = _base(change, "sql", dirname(change.path) or None)
    if "-- migrate:up" in text:  # dbmate keeps both directions in one file
        text = text.split("-- migrate:up", 1)[1].split("-- migrate:down", 1)[0]
    if "-- +goose Up" in text:
        text = text.split("-- +goose Up", 1)[1].split("-- +goose Down", 1)[0]
    if change.status != "D":
        migration.operations = sql.describe(text, new_tables if change.status == "A" else None)
    repeatable = _FLYWAY_REPEATABLE.match(basename(change.path)) is not None
    if change.status in "MT" and repeatable:
        migration.signals.append(
            Signal("info", "repeatable", "A repeatable migration: it is run again because it changed.")
        )
    elif change.status in "MT":
        migration.signals.append(_edited("the target database"))
    elif change.status == "D":
        message = "Deleted: tools that keep a checksum of applied files may refuse to run."
        migration.signals.append(Signal("check", "deleted-migration", message))
    elif change.status == "R":
        message = f"Renamed from {change.old_path}: a tool that tracks files by name may run it again."
        migration.signals.append(Signal("check", "renamed-migration", message))
    return migration


def _forward_part(text: str, kind: str) -> str:
    """The part of a script migration that runs on the way up, without its comments."""
    if kind == "rails":
        text = re.sub(r"(?m)#.*$", "", text)
        parts = re.split(r"(?m)^\s*def\s+(?:self\.)?(\w+)\b.*$", text)
        if len(parts) > 1:  # [before, name, body, name, body, ...]
            return "\n".join(body for name, body in zip(parts[1::2], parts[2::2], strict=False) if name != "down")
        return text
    text = re.sub(r"/\*.*?\*/", "", text, flags=re.DOTALL)
    text = re.sub(r"(?m)(?<![:'\"`])//.*$", "", text)
    marks = [(m.start(), next(g for g in m.groups() if g)) for m in _JS_DIRECTION.finditer(text)]
    if not any(direction == "up" for _, direction in marks):
        return text
    ends = [start for start, _ in marks[1:]] + [len(text)]
    return "\n".join(text[start:end] for (start, direction), end in zip(marks, ends, strict=False) if direction == "up")


def _script(change: FileChange, text: str, kind: str) -> Migration:
    migration = _base(change, kind, dirname(change.path) or None)
    if change.status != "D":
        body = _forward_part(text, kind)
        seen: set[str] = set()
        for pattern, level, code, label in _SCRIPT_CALLS:
            for match in pattern.finditer(body):
                table = match.group(1) if pattern.groups and match.group(1) else None
                summary = f"{label} `{table}`" if table else label
                if summary not in seen:
                    seen.add(summary)
                    migration.operations.append(Operation(code, summary, [Signal(level, code, _SCRIPT_MESSAGES[code])]))
        if not migration.operations:
            summary = "No drop, rename or lock was recognised by name (this kind of migration is not parsed)"
            migration.operations.append(Operation("script", summary))
    if change.status in "MT":
        migration.signals.append(_edited("the target database"))
    return migration


def _directory(repo: Repo, ref: str, directory: str, known: dict[str, str]) -> dict[str, str]:
    """The text of every Python file directly in ``directory`` at ``ref``; ``known`` holds those already read."""
    paths = [p for p in repo.list_files(ref, [directory]) if dirname(p) == directory and p.endswith(".py")]
    have = {p: known[p] for p in paths if p in known}
    return {**repo.read_many(ref, [p for p in paths if p not in have]), **have}


def _django_app(
    repo: Repo,
    old: str,
    new: str,
    directory: str,
    changed: list[FileChange],
    now: dict[str, str],
    before: dict[str, str],
) -> list[Migration]:
    def parse_all(texts: dict[str, str]) -> dict[str, django.Parsed]:
        named = {basename(p)[:-3]: django.parse(t) for p, t in texts.items() if basename(p) != "__init__.py"}
        return {name: parsed for name, parsed in named.items() if parsed is not None}

    directory_name = basename(dirname(directory)) if basename(directory) == "migrations" else basename(directory)
    parsed = parse_all(_directory(repo, new, directory, now))
    app = django.label_of(parsed, directory_name)
    by_name = {basename(c.path)[:-3]: c for c in changed}

    # the app as production has it: which models exist there, and whether it already ended twice
    earlier: dict[str, django.Parsed] = {}
    for place in sorted({directory} | {dirname(c.old_path) for c in changed if c.old_path}):
        earlier.update(parse_all(_directory(repo, old, place, before)))
    label_before = django.label_of(earlier, directory_name)
    production = django.AppState()
    for name in django.order(earlier, label_before):
        for call in earlier[name].operations:
            production.apply(call)
    on_production = frozenset(production.models)
    ends_before = django.leaves(earlier, label_before)

    described: dict[str, list[Operation]] = {}
    state = django.AppState()
    new_models: set[str] = set()  # created by the migrations that are new: their tables are empty
    order = django.order(parsed, app)
    for name in order:
        source = parsed[name]
        if name in by_name and by_name[name].status != "D":
            fresh = new_models if by_name[name].status == "A" else set()
            operations = []
            for call in source.operations:
                operations.append(django.describe(call, state, fresh, on_production))
                state.apply(call)
            described[name] = operations
        else:
            for call in source.operations:
                state.apply(call)

    ends = django.leaves(parsed, app)
    conflict = len(ends) > max(1, len(ends_before))  # one the promotion brings, not one production lives with
    squashed = {old_name: name for name, m in parsed.items() for a, old_name in m.replaces if a == app}
    found = []
    for change in sorted(
        changed, key=lambda c: order.index(basename(c.path)[:-3]) if basename(c.path)[:-3] in order else len(order)
    ):
        name = basename(change.path)[:-3]
        migration = _base(change, "django", app)
        this = parsed.get(name)
        if change.status == "D":
            if name in squashed:
                migration.signals.append(Signal("info", "squashed-away", f"Deleted: `{squashed[name]}` replaces it."))
            else:
                message = "Deleted and not replaced by a squash: a database that has not applied it yet never will, and one that has keeps a record of a migration that no longer exists."
                migration.signals.append(Signal("check", "deleted-migration", message))
            found.append(migration)
            continue
        if this is None:
            continue
        migration.operations = described.get(name, [])
        migration.depends_on = [f"{a}.{n}" for a, n in this.dependencies if a != app and a != "__setting__"]
        old_text = before.get(change.old_path or change.path)
        same_name = change.old_path is not None and basename(change.old_path) == basename(change.path)
        if change.status == "R" and not same_name:
            message = f"Renamed from {basename(change.old_path or '')}: Django tracks migrations by name, so a database that applied the old name runs this one again."
            migration.signals.append(Signal("attention", "renamed-migration", message))
        elif change.status in "MTR" and old_text is not None:
            was = django.parse(old_text)
            if was is not None and was.tree == this.tree:
                note = (
                    "Moved with its app; the name Django tracks is the same."
                    if change.status == "R"
                    else "Reformatted only: it does the same as before."
                )
                migration.signals.append(Signal("info", "layout-only", note))
            else:
                migration.signals.append(_edited("django_migrations on production"))
        if this.unread:
            message = "Its list of operations is put together at run time (added to another list, or built by a function), so only the part written out is shown here: open the migration."
            migration.signals.append(Signal("check", "unread-operations", message))
        if this.replaces:
            message = f"Squashes {len(this.replaces)} migrations; databases that applied them all skip it."
            replaced = [replaced_name for replaced_app, replaced_name in this.replaces if replaced_app == app]
            if replaced and change.status == "A" and all(replaced_name in earlier for replaced_name in replaced):
                # all of them were on the base already: production ran them, and will not run this
                message += " All of them are on production already, so nothing in it is flagged."
                for operation in migration.operations:
                    operation.signals = []
            migration.signals.append(Signal("info", "squash", message))
        if not this.atomic:
            message = "Runs outside a transaction: if it fails halfway, what ran stays."
            migration.signals.append(Signal("info", "non-atomic", message))
        if conflict and name in ends and change.status == "A":
            others = ", ".join(f"`{end}`" for end in ends if end != name)
            message = f"`{app}` ends in more than one migration ({others} and this one): `migrate` refuses to run until a merge migration joins them."
            migration.signals.append(Signal("attention", "conflicting-migrations", message))
        found.append(migration)
    return found


def _alembic_directory(
    repo: Repo,
    old: str,
    new: str,
    directory: str,
    changed: list[FileChange],
    now: dict[str, str],
    before: dict[str, str],
) -> list[Migration]:
    def identify(texts: dict[str, str]) -> dict[str, tuple[str | None, list[str]]]:
        return {p: alembic.identifiers(t) for p, t in texts.items() if alembic.looks_like(t)}

    revisions = identify(_directory(repo, new, directory, now))
    ends = alembic.heads(revisions)
    ends_before = alembic.heads(identify(_directory(repo, old, directory, before)))
    conflict = len(ends) > max(1, len(ends_before))  # a project with branches on purpose keeps its heads
    found = []
    new_tables: set[str] = set()
    position = {p: i for i, p in enumerate(_alembic_order(revisions))}
    for change in sorted(changed, key=lambda c: position.get(c.path, len(position))):
        migration = _base(change, "alembic", directory)
        text = now.get(change.path) if change.status != "D" else before.get(change.old_path or change.path)
        parsed = alembic.parse(text or "", new_tables if change.status == "A" else None)
        if parsed is None:
            if change.status != "D":
                found.append(_unparsed(change, "alembic"))
            continue
        if parsed.revision:
            known = parsed.revision in migration.name
            migration.name = migration.name if known else f"{parsed.revision} ({migration.name})"
        migration.depends_on = parsed.down_revisions
        if change.status == "D":
            message = "Deleted: a database stamped with this revision can no longer find it."
            migration.signals.append(Signal("check", "deleted-migration", message))
            found.append(migration)
            continue
        migration.operations = parsed.operations
        old_text = before.get(change.old_path or change.path)
        if change.status in "MT" and old_text is not None:
            earlier = alembic.parse(old_text)
            if earlier is not None and earlier.tree == parsed.tree:
                migration.signals.append(Signal("info", "layout-only", "Reformatted only: it does the same as before."))
            else:
                migration.signals.append(_edited("alembic_version on production"))
        if parsed.unread:
            message = "`upgrade()` does something that was not recognised as an operation (code of its own, or a helper from another module), so the list here may be incomplete: open the migration."
            migration.signals.append(Signal("check", "unread-operations", message))
        if conflict and change.path in ends and change.status == "A":
            message = f"There are {len(ends)} heads in {directory}: `alembic upgrade head` refuses to run until a merge revision joins them."
            migration.signals.append(Signal("attention", "conflicting-migrations", message))
        found.append(migration)
    return found


def _alembic_order(revisions: dict[str, tuple[str | None, list[str]]]) -> list[str]:
    """The files of a versions directory so that each revision comes after the ones it follows."""
    path_of = {revision: path for path, (revision, _) in revisions.items() if revision}
    ordered: list[str] = []
    done: set[str] = set()
    for start in sorted(revisions):
        stack = [(start, False)]  # no recursion: a history can be thousands of revisions long
        while stack:
            path, expanded = stack.pop()
            if expanded:
                ordered.append(path)
            elif path not in done:
                done.add(path)
                stack.append((path, True))
                stack += [(path_of[down], False) for down in revisions[path][1] if down in path_of]
    return ordered
