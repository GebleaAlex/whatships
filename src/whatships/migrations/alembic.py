"""Alembic revisions, read from their source: what ``upgrade()`` asks the database to do."""

from __future__ import annotations

import ast
import re
from dataclasses import dataclass, field

from ..model import Operation, Signal
from . import sql

_OLD_CODE = "Code still running on production from before this promotion fails once the migration has run."
_REVISION = re.compile(r"^(?:down_)?revision\b", re.MULTILINE)


@dataclass(slots=True)
class Revision:
    revision: str | None = None
    down_revisions: list[str] = field(default_factory=list)
    operations: list[Operation] = field(default_factory=list)
    tree: str = ""
    unread: bool = False  # upgrade() does something that was not recognised as an operation


def looks_like(source: str) -> bool:
    return "down_revision" in source and _REVISION.search(source) is not None


def identifiers(source: str) -> tuple[str | None, list[str]]:
    """``(revision, down_revisions)`` of a file, without describing what it does."""
    try:
        module = ast.parse(source)
    except (SyntaxError, ValueError, RecursionError):
        return None, []
    revision: str | None = None
    down: list[str] = []
    for node in module.body:
        if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name) and node.value is not None:
            name, value = node.target.id, node.value
        elif isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
            name, value = node.targets[0].id, node.value
        else:
            continue
        if name == "revision" and isinstance(value, ast.Constant) and isinstance(value.value, str):
            revision = value.value
        elif name == "down_revision":
            items = value.elts if isinstance(value, ast.Tuple | ast.List) else [value]
            down = [item.value for item in items if isinstance(item, ast.Constant) and isinstance(item.value, str)]
    return revision, down


_Function = ast.FunctionDef | ast.AsyncFunctionDef
# Calls that do nothing to the database, so a migration that makes them was still read whole.
_HARMLESS = {"print", "len", "range", "str", "int", "list", "dict", "set", "tuple", "sorted", "isinstance", "getattr"}
_NOT_OPERATIONS = {"batch_alter_table", "f", "get_bind", "get_context", "inline_literal", "implementation_for"}


def parse(source: str, new_tables: set[str] | None = None) -> Revision | None:
    try:
        module = ast.parse(source)
    except (SyntaxError, ValueError, RecursionError):
        return None
    try:
        return _parse(module, source, new_tables)
    except RecursionError:  # an expression thousands of terms long
        return None


def _parse(module: ast.Module, source: str, new_tables: set[str] | None) -> Revision:
    revision, down = identifiers(source)
    parsed = Revision(revision, down, tree=ast.dump(module))
    functions = {node.name: node for node in module.body if isinstance(node, _Function)}
    for node in ast.walk(module):  # methods and nested helpers: reached as obj.name()
        if isinstance(node, _Function):
            functions.setdefault(node.name, node)
    # "multidb" projects write upgrade_<engine>() and reach them through globals(): read them all
    entries = [node for name, node in functions.items() if name == "upgrade" or name.startswith("upgrade_")]
    if not entries:
        parsed.unread = True
        return parsed
    reader = _Upgrade(new_tables if new_tables is not None else set(), _op_names(module), functions)
    reader.imported = _imported(module) - reader.ops - reader.packages - _WELL_KNOWN
    for entry in entries:
        reader.enter(entry)
    parsed.operations = reader.operations
    parsed.unread = reader.unread
    return parsed


# Modules whose calls do nothing to the schema: a migration that calls them was still read whole.
_WELL_KNOWN = {
    "sa", "sqlalchemy", "logging", "logger", "log", "os", "sys", "time", "datetime", "json", "re", "uuid",
    "warnings", "typing", "context", "postgresql", "mysql", "sqlite", "mssql", "oracle", "orm", "func", "text",
}  # fmt: skip


def _imported(module: ast.Module) -> set[str]:
    """Every name an import statement of the file binds."""
    names: set[str] = set()
    for node in ast.walk(module):
        if isinstance(node, ast.Import | ast.ImportFrom):
            names |= {(alias.asname or alias.name).split(".")[0] for alias in node.names}
    return names


def _root(node: ast.expr) -> str | None:
    """The name an attribute chain starts from: ``helpers`` in ``helpers.db.drop``."""
    while isinstance(node, ast.Attribute):
        node = node.value
    return node.id if isinstance(node, ast.Name) else None


def _op_names(module: ast.Module) -> tuple[set[str], set[str]]:
    """The names that stand for ``alembic.op``, and those that stand for the ``alembic`` package."""
    ops: set[str] = {"op"}
    packages: set[str] = set()
    for node in ast.walk(module):
        if isinstance(node, ast.ImportFrom) and node.module == "alembic":
            ops |= {alias.asname or alias.name for alias in node.names if alias.name == "op"}
        elif isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "alembic.op" and alias.asname:
                    ops.add(alias.asname)
                elif alias.name in ("alembic", "alembic.op"):
                    packages.add(alias.asname or "alembic")
    return ops, packages


class _Upgrade(ast.NodeVisitor):
    """Walks ``upgrade()`` in order, knowing which names stand for ``op`` and for a table in a batch."""

    def __init__(self, new_tables: set[str], names: tuple[set[str], set[str]], functions: dict[str, _Function]) -> None:
        self.new_tables = new_tables  # created by this promotion: empty, and unknown to production
        self.ops, self.packages = names
        self.functions = functions
        self.entered: set[str] = set()
        self.operations: list[Operation] = []
        self.unread = False
        self.batches: dict[str, str] = {}  # the name bound by "with op.batch_alter_table(t) as name" -> t
        self.imported: set[str] = set()  # names from other modules, the well-known ones left out
        self.conditional = 0  # inside an if, a try or a loop: what happens there may not happen

    def _maybe(self, node: ast.AST) -> None:
        self.conditional += 1
        self.generic_visit(node)
        self.conditional -= 1

    def visit_If(self, node: ast.If) -> None:
        self._maybe(node)

    def visit_Try(self, node: ast.Try) -> None:
        self._maybe(node)

    def visit_For(self, node: ast.For) -> None:
        self._maybe(node)

    def visit_While(self, node: ast.While) -> None:
        self._maybe(node)

    def visit_IfExp(self, node: ast.IfExp) -> None:
        self._maybe(node)

    def enter(self, function: _Function) -> None:
        if function.name not in self.entered:
            self.entered.add(function.name)
            for statement in function.body:
                self.visit(statement)

    def _is_op(self, node: ast.expr) -> bool:
        if isinstance(node, ast.Name):
            return node.id in self.ops
        return (
            isinstance(node, ast.Attribute)
            and node.attr == "op"
            and isinstance(node.value, ast.Name)
            and node.value.id in self.packages
        )

    def _with(self, node: ast.With | ast.AsyncWith) -> None:
        for item in node.items:
            call = item.context_expr
            if (
                isinstance(call, ast.Call)
                and isinstance(call.func, ast.Attribute)
                and call.func.attr == "batch_alter_table"
                and isinstance(item.optional_vars, ast.Name)
            ):
                self.batches[item.optional_vars.id] = _table(call, call.args[0] if call.args else None) or "?"
        self.generic_visit(node)

    def visit_With(self, node: ast.With) -> None:
        self._with(node)

    def visit_AsyncWith(self, node: ast.AsyncWith) -> None:
        self._with(node)

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        self.functions.setdefault(node.name, node)  # a helper defined inside upgrade(): read when it is called

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        self.functions.setdefault(node.name, node)

    def visit_Call(self, node: ast.Call) -> None:
        func = node.func
        if isinstance(func, ast.Attribute):
            method = func.attr
            if self._is_op(func.value):
                if method not in _NOT_OPERATIONS:
                    self._add(method, node, None)
                    self._follow(node)
                    return
            elif isinstance(func.value, ast.Name) and func.value.id in self.batches:
                self._add(method, node, self.batches[func.value.id])
                return
            elif method in ("execute", "exec_driver_sql", "executescript"):
                # connection.execute(...), op.get_bind().execute(...), session.execute(...)
                self.operations.extend(_execute(node.args[0] if node.args else None, self.new_tables))
                self.visit(func.value)
                return
            elif method in self.functions and method not in ("get", "add", "update", "run_sync"):
                self.enter(self.functions[method])  # a method of a class in this file: Cleanup().run()
            elif any(self._is_op(argument) for argument in node.args) or _root(func.value) in self.imported:
                # op handed to a helper, or a helper of another module called: its work is not in this file
                self.unread = True
        elif isinstance(func, ast.Name):
            if func.id in self.functions:
                self.enter(self.functions[func.id])
            elif func.id not in _HARMLESS and func.id[:1].islower():
                self.unread = True  # a helper from another module: what it does is not in this file
        self._follow(node)
        self.generic_visit(node)

    def _follow(self, node: ast.Call) -> None:
        """Functions of this file handed to something that will call them (``op.run_async(fn)``)."""
        for argument in [*node.args, *(k.value for k in node.keywords)]:
            if isinstance(argument, ast.Name) and argument.id in self.functions:
                self.enter(self.functions[argument.id])

    def _add(self, method: str, node: ast.Call, batch_table: str | None) -> None:
        if method == "execute":
            self.operations.extend(_execute(node.args[0] if node.args else _keyword(node, "sqltext"), self.new_tables))
            return
        operations, table = _describe(method, node, batch_table)
        # created for certain, and only then new: under a condition, or "if not exists", it may have been there
        certain = not self.conditional and not _is(_keyword(node, "if_not_exists"), True)
        if method == "create_table" and table and certain:
            self.new_tables.add(table.lower())
        elif method == "create_table":
            pass
        elif table and table.lower() in self.new_tables:
            for operation in operations:
                operation.signals = []
        self.operations.extend(operations)


def _table(call: ast.Call, name: ast.expr | None) -> str | None:
    """The table a call names, with its schema when it gives one: ``archive.users`` is not ``users``."""
    table = _text(name)
    schema = _text(_keyword(call, "schema")) or _text(_keyword(call, "source_schema"))
    return f"{schema}.{table}" if table and schema else table


def _text(node: ast.expr | None) -> str | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.Call) and node.args and isinstance(node.func, ast.Attribute | ast.Name):
        name = node.func.attr if isinstance(node.func, ast.Attribute) else node.func.id
        if name in ("text", "DDL", "f"):  # sa.text("..."), op.f("name")
            return _text(node.args[0])
    return None


def _keyword(call: ast.Call, name: str) -> ast.expr | None:
    return next((k.value for k in call.keywords if k.arg == name), None)


def _is(node: ast.expr | None, value: bool) -> bool:
    return isinstance(node, ast.Constant) and node.value is value


def _execute(statement: ast.expr | None, new_tables: set[str] | None = None) -> list[Operation]:
    literal = _text(statement)
    if literal is None:
        message = "The SQL is built at run time and could not be read here: open the migration."
        return [Operation("execute", "Run SQL built at run time", [Signal("check", "unread-sql", message)])]
    return sql.describe(literal, new_tables) or [Operation("execute", "Run SQL: nothing")]


def _describe(method: str, call: ast.Call, batch_table: str | None) -> tuple[list[Operation], str | None]:
    """The operation in words, and the table it is on when that is known."""
    args = list(call.args)
    table = batch_table or _table(call, args.pop(0) if args and method not in _NAME_FIRST else None)
    if method in (
        "create_index",
        "create_foreign_key",
        "create_unique_constraint",
        "create_check_constraint",
        "create_primary_key",
    ):
        named = (
            _keyword(call, "table_name")
            or _keyword(call, "source_table")
            or (call.args[1] if len(call.args) > 1 else None)
        )
        table = batch_table or _table(call, named)
    return _operations(method, call, batch_table, args, table or "?"), table


def _operations(
    method: str, call: ast.Call, batch_table: str | None, args: list[ast.expr], table: str
) -> list[Operation]:

    def op(summary: str, level: str | None = None, code: str = "", message: str = "") -> list[Operation]:
        signals = [Signal(level, code, message)] if level else []  # type: ignore[arg-type]
        return [Operation(method, summary, signals, table if table != "?" else None)]

    if method == "create_table":
        return op(f"Create table `{table}`")
    if method == "drop_table":
        return op(f"Drop table `{table}`", "attention", "drops-table", f"Drops `{table}` with its data. {_OLD_CODE}")
    if method == "rename_table":
        new = _text(args[0] if args else _keyword(call, "new_table_name")) or "?"
        return op(f"Rename table `{table}` to `{new}`", "attention", "renames-table", f"Renames `{table}`. {_OLD_CODE}")
    if method == "add_column":
        column = args[0] if args else _keyword(call, "column")
        name = _text(column.args[0]) if isinstance(column, ast.Call) and column.args else None
        label = f"`{table}.{name or '?'}`"
        if isinstance(column, ast.Call):
            not_null = _is(_keyword(column, "nullable"), False)
            has_default = _keyword(column, "server_default") is not None
            if not_null and not has_default:
                message = (
                    f"{label} is NOT NULL without a server default: on PostgreSQL and SQL Server the migration "
                    f"fails if `{table}` has rows (MySQL fills in a default of its own)."
                )
                return op(f"Add column {label} (NOT NULL, no default)", "attention", "not-null-no-default", message)
            if _is(_keyword(column, "unique"), True) or _is(_keyword(column, "index"), True):
                message = f"Adds {label} with an index on `{table}`: on PostgreSQL, writes wait while it is built on a large table."
                return op(f"Add column {label} with an index", "check", "index-build", message)
        return op(f"Add column {label}")
    if method == "drop_column":
        name = _text(args[0] if args else _keyword(call, "column_name")) or "?"
        return op(
            f"Drop column `{table}.{name}`",
            "attention",
            "drops-column",
            f"Drops `{table}.{name}` with its data. {_OLD_CODE}",
        )
    if method == "alter_column":
        name = _text(args[0] if args else _keyword(call, "column_name")) or "?"
        label = f"`{table}.{name}`"
        found: list[Operation] = []
        if (new_name := _text(_keyword(call, "new_column_name"))) is not None:
            found += op(
                f"Rename column {label} to `{new_name}`", "attention", "renames-column", f"Renames {label}. {_OLD_CODE}"
            )
        if _keyword(call, "type_") is not None:
            message = f"Changing the type of {label} may rewrite `{table}` and lock it while it does."
            found += op(f"Change the type of {label}", "check", "changes-type", message)
        if _is(_keyword(call, "nullable"), False):
            message = f"Scans `{table}` under a lock to check {label} has no NULLs, and fails if it finds one."
            found += op(f"Set {label} NOT NULL", "check", "sets-not-null", message)
        return found or op(f"Alter column {label}")
    if method == "create_index":
        name = _text(call.args[0] if call.args else _keyword(call, "index_name"))
        on = table
        unique = "unique " if _is(_keyword(call, "unique"), True) else ""
        summary = f"Create {unique}index" + (f" `{name}`" if name else "") + f" on `{on}`"
        if _is(_keyword(call, "postgresql_concurrently"), True):
            return op(summary + " concurrently")
        message = f"On PostgreSQL, building an index on `{on}` blocks writes to it until done, unless postgresql_concurrently=True."
        return op(summary, "check", "index-build", message)
    if method in (
        "create_foreign_key",
        "create_unique_constraint",
        "create_check_constraint",
        "create_primary_key",
        "create_exclude_constraint",
    ):
        kind = method.removeprefix("create_").replace("_", " ")
        name = _text(call.args[0] if call.args else None)
        on = table
        message = f"Checks or indexes every existing row of `{on}` under a lock, and fails if one breaks the rule."
        return op(f"Add {kind}" + (f" `{name}`" if name else "") + f" on `{on}`", "check", "constraint-build", message)
    if method in ("drop_index", "drop_constraint"):
        name = _text(call.args[0] if call.args else None) or "?"
        return op(f"Drop {method.removeprefix('drop_')} `{name}`")
    if method in ("bulk_insert", "create_table_comment", "drop_table_comment", "create_sequence", "drop_sequence"):
        return op(method.replace("_", " ").capitalize() + (f" on `{table}`" if table != "?" else ""))
    return op(f"`op.{method}(…)`" + (f" on `{table}`" if table != "?" else ""))


# Methods whose first argument is not the table (the name of what is created comes first, or SQL).
_NAME_FIRST = {
    "execute",
    "create_index",
    "drop_index",
    "create_foreign_key",
    "create_unique_constraint",
    "create_check_constraint",
    "create_primary_key",
    "create_exclude_constraint",
    "drop_constraint",
}


def heads(revisions: dict[str, tuple[str | None, list[str]]]) -> list[str]:
    """Files (path -> identifiers) whose revision nothing else follows. More than one needs a merge revision."""
    followed = {down for _, downs in revisions.values() for down in downs}
    return sorted(path for path, (revision, _) in revisions.items() if revision and revision not in followed)
