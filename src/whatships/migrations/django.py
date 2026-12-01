"""Django migrations, read from their source and never imported or run.

A migration file is a list of operations written as plain calls, so its syntax tree says what
it does. Two things take more than reading one file:

* ``AlterField`` only states the new definition. Whether it changes the database (a type, NOT
  NULL, an index) or only Python (choices, help text) depends on the old one, so the earlier
  migrations of the app are replayed to know every field as it was.
* A branch that adds ``0042_a`` while another adds ``0042_b`` leaves the app with two ends, and
  ``migrate`` refuses to run. That shows in the graph of the app, not in either file.
"""

from __future__ import annotations

import ast
import re
from dataclasses import dataclass, field

from ..model import Operation, Signal
from . import sql

# Keyword arguments of a field that live in Python only: changing them touches no table.
_PYTHON_ONLY = {
    "choices",
    "help_text",
    "verbose_name",
    "validators",
    "blank",
    "editable",
    "error_messages",
    "related_name",
    "related_query_name",
    "limit_choices_to",
    "upload_to",
    "storage",
    "on_delete",
    "default",  # Django applies defaults itself; the column has none (db_default is the other one)
    "auto_now",
    "auto_now_add",
    "serialize",
    "encoder",
    "decoder",
    "swappable",
    "path",
    "match",
    "recursive",
    "allow_files",
    "allow_folders",
    "width_field",
    "height_field",
    "protocol",
    "unpack_ipv4",
}
_RELATIONS = {"ForeignKey", "OneToOneField", "ManyToManyField", "TreeForeignKey", "ParentalKey"}
# Fields Django fills with an empty string by itself when a column is added and blank=True.
_TEXTUAL = {
    "CharField",
    "TextField",
    "SlugField",
    "EmailField",
    "URLField",
    "FileField",
    "ImageField",
    "FilePathField",
    "CommaSeparatedIntegerField",
}
# The built-in fields that are one column in the table. Only for these is "NOT NULL without a
# default" asserted: a field class whatships does not know may fill itself in, or have no column.
_COLUMNS = _TEXTUAL | {
    "IntegerField",
    "BigIntegerField",
    "SmallIntegerField",
    "PositiveIntegerField",
    "PositiveBigIntegerField",
    "PositiveSmallIntegerField",
    "FloatField",
    "DecimalField",
    "BooleanField",
    "DateField",
    "DateTimeField",
    "TimeField",
    "DurationField",
    "UUIDField",
    "BinaryField",
    "JSONField",
    "GenericIPAddressField",
    "IPAddressField",
    "ForeignKey",
    "OneToOneField",
    "ArrayField",
    "HStoreField",
}
# Operations of django.contrib.postgres that say what they do in their name.
_QUIET = {"AddConstraintNotValid", "CreateCollation", "RemoveCollation"}
_SIGNATURES = {
    "CreateModel": ("name", "fields", "options", "bases", "managers"),
    "DeleteModel": ("name",),
    "RenameModel": ("old_name", "new_name"),
    "AlterModelTable": ("name", "table"),
    "AlterModelTableComment": ("name", "table_comment"),
    "AlterUniqueTogether": ("name", "unique_together"),
    "AlterIndexTogether": ("name", "index_together"),
    "AlterOrderWithRespectTo": ("name", "order_with_respect_to"),
    "AlterModelOptions": ("name", "options"),
    "AlterModelManagers": ("name", "managers"),
    "AddField": ("model_name", "name", "field", "preserve_default"),
    "RemoveField": ("model_name", "name"),
    "AlterField": ("model_name", "name", "field", "preserve_default"),
    "RenameField": ("model_name", "old_name", "new_name"),
    "AddIndex": ("model_name", "index"),
    "RemoveIndex": ("model_name", "name"),
    "RenameIndex": ("model_name", "new_name", "old_name", "old_fields"),
    "AddConstraint": ("model_name", "constraint"),
    "RemoveConstraint": ("model_name", "name"),
    "AddIndexConcurrently": ("model_name", "index"),
    "RemoveIndexConcurrently": ("model_name", "name"),
    "RunPython": ("code", "reverse_code", "atomic", "hints", "elidable"),
    "RunSQL": ("sql", "reverse_sql", "state_operations", "hints", "elidable"),
    "SeparateDatabaseAndState": ("database_operations", "state_operations"),
}
_OFF_BY_DEFAULT = {"null", "unique", "db_index", "primary_key"}
_OLD_CODE = "Code still running on production from before this promotion fails once the migration has run."


@dataclass(slots=True)
class FieldDef:
    kind: str  # "CharField"
    options: dict[str, str] = field(default_factory=dict)  # keyword -> its source text
    target: str | None = None  # what a relation points at

    def flag(self, name: str) -> bool:
        return self.options.get(name) == "True"


@dataclass(slots=True)
class Parsed:
    """A migration file as far as its syntax says."""

    dependencies: list[tuple[str, str]] = field(default_factory=list)
    operations: list[ast.Call] = field(default_factory=list)
    replaces: list[tuple[str, str]] = field(default_factory=list)
    atomic: bool = True
    initial: bool = False
    tree: str = ""  # the syntax tree as text: equal for two files that differ only in layout
    unread: bool = False  # the operations are put together at run time: not all of them were read


def parse(source: str) -> Parsed | None:
    """Read a migration, or ``None`` when ``source`` is not Python or holds no ``Migration`` class."""
    try:
        module = ast.parse(source)
    except (SyntaxError, ValueError, RecursionError):
        return None
    migration = next((n for n in module.body if isinstance(n, ast.ClassDef) and n.name == "Migration"), None)
    if migration is None:
        return None
    try:
        return _parse(module, migration)
    except RecursionError:  # an expression thousands of terms long: read by Python, not by a tree walk
        return None


def _parse(module: ast.Module, migration: ast.ClassDef) -> Parsed:
    parsed = Parsed(tree=ast.dump(module))
    assigned = 0
    for node in migration.body:
        if (
            isinstance(node, ast.AugAssign)
            and isinstance(node.target, ast.Name)
            and node.target.id == "operations"
            and isinstance(node.op, ast.Add)
        ):
            more, _ = _operations(node.value)  # operations += [...]: read, and said to be put together
            parsed.operations += more
            parsed.unread = True
            continue
        if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name) and node.value is not None:
            name, value = node.target.id, node.value
        elif isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
            name, value = node.targets[0].id, node.value
        else:
            continue
        if name == "operations":
            parsed.operations, parsed.unread = _operations(value)
            assigned += 1
        elif name in ("dependencies", "replaces") and isinstance(value, ast.List | ast.Tuple):
            pairs = [_pair(item) for item in value.elts]
            setattr(parsed, name, [pair for pair in pairs if pair is not None])
        elif name == "atomic":
            parsed.atomic = not (isinstance(value, ast.Constant) and value.value is False)
        elif name == "initial":
            parsed.initial = isinstance(value, ast.Constant) and value.value is True
    # the list is mentioned again somewhere (operations.append(...) under an if, Migration.operations
    # changed after the class): what it holds when Django runs is not only what was read
    mentions = sum(
        1
        for node in ast.walk(module)
        if (isinstance(node, ast.Name) and node.id == "operations")
        or (isinstance(node, ast.Attribute) and node.attr == "operations")
    )
    if mentions > assigned:
        parsed.unread = True
    return parsed


def _operations(value: ast.expr) -> tuple[list[ast.Call], bool]:
    """The operations written out in ``value``, and whether some of it could not be read.

    ``operations = [A(), B()]`` is read whole. ``COMMON + [A()]``, ``[*EARLIER, A()]`` or
    ``build()`` hold operations this reader cannot see, and saying so matters more than the list.
    """
    if isinstance(value, ast.List | ast.Tuple):
        calls = [item for item in value.elts if isinstance(item, ast.Call)]
        return calls, len(calls) != len(value.elts)
    if isinstance(value, ast.BinOp) and isinstance(value.op, ast.Add):
        left, _ = _operations(value.left)
        right, _ = _operations(value.right)
        return left + right, True
    return [], True


def syntax_error(source: str) -> bool:
    """Whether ``source`` is not Python this interpreter can parse, or not Python a tree walk can read."""
    try:
        ast.dump(ast.parse(source))
    except (SyntaxError, ValueError, RecursionError):
        return True
    return False


def _pair(node: ast.expr) -> tuple[str, str] | None:
    if isinstance(node, ast.Tuple | ast.List) and len(node.elts) == 2:
        app, name = (_text(element) for element in node.elts)
        if app is not None and name is not None:
            return app, name
    return None


def _text(node: ast.expr | None) -> str | None:
    return node.value if isinstance(node, ast.Constant) and isinstance(node.value, str) else None


def _name_of(call: ast.Call) -> str:
    func = call.func
    return func.attr if isinstance(func, ast.Attribute) else func.id if isinstance(func, ast.Name) else "?"


def _arguments(call: ast.Call) -> dict[str, ast.expr]:
    """The arguments of an operation by name, whether they were given by position or by keyword."""
    names = _SIGNATURES.get(_name_of(call), ())
    found: dict[str, ast.expr] = dict(zip(names, call.args, strict=False))
    found.update({keyword.arg: keyword.value for keyword in call.keywords if keyword.arg})
    return found


def _field(node: ast.expr | None) -> FieldDef | None:
    if not isinstance(node, ast.Call):
        return None
    definition = FieldDef(_name_of(node))
    definition.options = {keyword.arg: ast.unparse(keyword.value) for keyword in node.keywords if keyword.arg}
    if definition.kind in _RELATIONS or "to" in definition.options:
        target = node.args[0] if node.args else next((k.value for k in node.keywords if k.arg == "to"), None)
        definition.target = _text(target) or (ast.unparse(target) if target is not None else None)
        definition.options.pop("to", None)
    return definition


class AppState:
    """Every model of one app with its fields, as the migrations replayed so far leave them."""

    def __init__(self) -> None:
        self.models: dict[str, dict[str, FieldDef]] = {}
        self.tableless: set[str] = set()  # proxy and unmanaged models: Django touches no table for them
        self.proxies: set[str] = set()  # of those, the ones that can never have one

    def apply(self, call: ast.Call) -> None:
        kind, args = _name_of(call), _arguments(call)
        model = (_text(args.get("model_name")) or _text(args.get("name")) or "").lower()
        if kind == "CreateModel":
            fields: dict[str, FieldDef] = {}
            listed = args.get("fields")
            for item in listed.elts if isinstance(listed, ast.List | ast.Tuple) else []:
                if isinstance(item, ast.Tuple | ast.List) and len(item.elts) == 2:
                    name, definition = _text(item.elts[0]), _field(item.elts[1])
                    if name and definition:
                        fields[name] = definition
            created = (_text(args.get("name")) or "").lower()
            self.models[created] = fields
            # the name may have been a proxy's once: what counts is how it is created now
            self.tableless.discard(created)
            self.proxies.discard(created)
            if _is_true(_flag(args.get("options"), "proxy")):
                self.proxies.add(created)
                self.tableless.add(created)
            elif _is_false(_flag(args.get("options"), "managed")):
                self.tableless.add(created)
        elif kind == "AlterModelOptions":
            # the options are given whole: a model once unmanaged and now without the flag has a table
            if model not in self.proxies:
                if _is_false(_flag(args.get("options"), "managed")):
                    self.tableless.add(model)
                else:
                    self.tableless.discard(model)
        elif kind == "DeleteModel":
            self.models.pop(model, None)
            self.tableless.discard(model)
            self.proxies.discard(model)
        elif kind == "RenameModel":
            old, new = (_text(args.get(key)) or "" for key in ("old_name", "new_name"))
            if old.lower() in self.models:
                self.models[new.lower()] = self.models.pop(old.lower())
            if old.lower() in self.tableless:
                self.tableless.discard(old.lower())
                self.tableless.add(new.lower())
            if old.lower() in self.proxies:
                self.proxies.discard(old.lower())
                self.proxies.add(new.lower())
        elif kind in ("AddField", "AlterField"):
            name, definition = _text(args.get("name")), _field(args.get("field"))
            if name and definition:
                self.models.setdefault(model, {})[name] = definition
        elif kind == "RemoveField":
            self.models.get(model, {}).pop(_text(args.get("name")) or "", None)
        elif kind == "RenameField":
            fields = self.models.get(model, {})
            old, new = (_text(args.get(key)) or "" for key in ("old_name", "new_name"))
            if old in fields:
                fields[new] = fields.pop(old)
        elif kind == "SeparateDatabaseAndState" or kind == "RunSQL":
            listed = args.get("state_operations")
            for item in listed.elts if isinstance(listed, ast.List | ast.Tuple) else []:
                if isinstance(item, ast.Call):
                    self.apply(item)


def _is_true(node: ast.expr | None) -> bool:
    return isinstance(node, ast.Constant) and node.value is True


def _is_false(node: ast.expr | None) -> bool:
    return isinstance(node, ast.Constant) and node.value is False


def _flag(options: ast.expr | None, name: str) -> ast.expr | None:
    if not isinstance(options, ast.Dict):
        return None
    flags = {_text(k): v for k, v in zip(options.keys, options.values, strict=False) if k is not None}
    return flags.get(name)


def describe(
    call: ast.Call, state: AppState, new_models: set[str] | None = None, on_production: frozenset[str] = frozenset()
) -> Operation:
    """One operation in words, with what to watch for. ``state`` is the app before it runs.

    ``new_models`` are the models this promotion creates (lower case). Their tables are empty
    and unknown to the code on production, so nothing done to them is a risk; the set is
    kept up to date as models are created. ``on_production`` are the models production already
    has: a squash "creates" them again without making them new.
    """
    operation = _describe(call, state, new_models if new_models is not None else set(), on_production)
    kind, args = _name_of(call), _arguments(call)
    fresh = new_models if new_models is not None else set()
    model = (_text(args.get("model_name")) or _text(args.get("name")) or "").lower()
    if model in state.tableless and kind not in ("CreateModel", "RunPython", "RunSQL", "SeparateDatabaseAndState"):
        if operation.signals:
            operation.summary += " (a proxy or unmanaged model: no table of Django's is touched)"
        operation.signals = []
    if kind == "CreateModel":
        if model not in on_production:
            fresh.add(model)
    elif kind == "RenameModel":
        old, new = ((_text(args.get(key)) or "").lower() for key in ("old_name", "new_name"))
        if old in fresh:
            fresh.discard(old)
            fresh.add(new)
            operation.signals = []
    elif model in fresh and kind not in ("RunPython", "RunSQL", "SeparateDatabaseAndState"):
        operation.signals = [s for s in operation.signals if s.code == "custom-operation"]
    return operation


def _describe(call: ast.Call, state: AppState, new_models: set[str], on_production: frozenset[str]) -> Operation:
    kind, args = _name_of(call), _arguments(call)
    model = _text(args.get("model_name")) or _text(args.get("name")) or "?"
    name = _text(args.get("name")) or "?"
    column = f"`{model}.{name}`"

    def op(summary: str, *signals: Signal) -> Operation:
        return Operation(kind, summary, list(signals))

    if kind == "CreateModel":
        listed = args.get("fields")
        count = len(listed.elts) if isinstance(listed, ast.List | ast.Tuple) else 0
        return op(f"Create model `{name}` ({count} field{'s' if count != 1 else ''})")
    if kind == "DeleteModel":
        return op(
            f"Delete model `{name}`",
            Signal("attention", "drops-table", f"Drops the table of `{name}` with its data. {_OLD_CODE}"),
        )
    if kind == "RenameModel":
        old, new = _text(args.get("old_name")) or "?", _text(args.get("new_name")) or "?"
        message = f"Renames the table of `{old}` (unless db_table is set). {_OLD_CODE}"
        return op(f"Rename model `{old}` to `{new}`", Signal("attention", "renames-table", message))
    if kind == "AlterModelTable":
        table = _text(args.get("table")) or "?"
        return op(
            f"Move model `{name}` to table `{table}`",
            Signal("attention", "renames-table", f"Renames the table of `{name}`. {_OLD_CODE}"),
        )
    if kind == "RemoveField":
        return op(
            f"Remove field {column}",
            Signal("attention", "drops-column", f"Drops the column of {column} with its data. {_OLD_CODE}"),
        )
    if kind == "RenameField":
        old, new = _text(args.get("old_name")) or "?", _text(args.get("new_name")) or "?"
        message = f"Renames the column of `{model}.{old}` (unless db_column is set). {_OLD_CODE}"
        return op(f"Rename field `{model}.{old}` to `{new}`", Signal("attention", "renames-column", message))
    if kind == "AddField":
        return _add_field(kind, column, model, _field(args.get("field")))
    if kind == "AlterField":
        before = state.models.get(model.lower(), {}).get(name)
        return _alter_field(kind, column, model, before, _field(args.get("field")))
    if kind in ("AddIndex", "AddConstraint"):
        what = args.get("index") or args.get("constraint")
        described = _name_of(what) if isinstance(what, ast.Call) else "index"
        label = (
            next((_text(k.value) for k in what.keywords if k.arg == "name"), None)
            if isinstance(what, ast.Call)
            else None
        )
        summary = f"Add {_words(described)}" + (f" `{label}`" if label else "") + f" on `{model}`"
        if kind == "AddIndex":
            message = f"On PostgreSQL, building an index on `{model}` blocks writes to it until done; AddIndexConcurrently does not."
            return op(summary, Signal("check", "index-build", message))
        message = f"Checks every existing row of `{model}` under a lock, and fails if one breaks the rule."
        return op(summary, Signal("check", "constraint-build", message))
    if kind in ("AlterUniqueTogether", "AlterIndexTogether"):
        which = "unique_together" if kind == "AlterUniqueTogether" else "index_together"
        value = args.get(which)
        emptied = (isinstance(value, ast.Constant) and value.value is None) or (
            isinstance(value, ast.Set | ast.List | ast.Tuple) and not value.elts
        )
        if emptied:
            return op(f"Clear {which} on `{name}`")
        message = f"Builds an index on `{name}` under a lock; a unique one fails if existing rows repeat."
        return op(f"Change {which} on `{name}`", Signal("check", "index-build", message))
    if kind in ("AddIndexConcurrently", "RemoveIndexConcurrently"):
        return op(f"{'Add' if kind.startswith('Add') else 'Remove'} an index on `{model}` concurrently")
    if kind in ("RemoveIndex", "RemoveConstraint"):
        return op(f"Remove {'index' if kind == 'RemoveIndex' else 'constraint'} `{name}` from `{model}`")
    if kind == "RenameIndex":
        return op(f"Rename an index on `{model}` to `{_text(args.get('new_name')) or '?'}`")
    if kind == "RunPython":
        code = args.get("code")
        function = ast.unparse(code) if code is not None else "?"
        reverse = args.get("reverse_code")
        one_way = reverse is None or (isinstance(reverse, ast.Constant) and reverse.value is None)
        message = f"Runs `{function}` against production data; how long it takes depends on the data."
        if one_way:
            message += " It has no reverse, so the migration cannot be rolled back."
        return op(f"Run Python: `{function}`", Signal("check", "data-migration", message))
    if kind == "RunSQL":
        return _run_sql(kind, args)
    if kind == "SeparateDatabaseAndState":
        listed = args.get("database_operations")
        inner = [
            describe(item, state, new_models, on_production)
            for item in (listed.elts if isinstance(listed, ast.List | ast.Tuple) else [])
            if isinstance(item, ast.Call)
        ]
        signals = [signal for operation in inner for signal in operation.signals]
        if not inner:
            return op("Change Django's view of the models only (no database operation)")
        return Operation(kind, "State and database changed separately: " + "; ".join(o.summary for o in inner), signals)
    if kind in ("AlterModelOptions", "AlterModelManagers", "AlterModelTableComment"):
        return op(f"Change options of `{name}` (no change to the table)")
    if kind == "AlterOrderWithRespectTo":
        return op(f"Change ordering of `{name}` (adds or removes the `_order` column)")
    if kind.endswith("Extension"):
        return op(f"Create the PostgreSQL extension ({kind})")
    if kind in _QUIET:
        return op(f"{_words(kind).capitalize()} on `{model}`" if model != "?" else _words(kind).capitalize())
    if kind == "ValidateConstraint":
        message = f"Checks every row of `{model}` against the constraint; writes go on meanwhile."
        return op(f"Validate constraint `{name}` on `{model}`", Signal("check", "constraint-build", message))
    message = f"`{kind}` is not an operation whatships knows: read the migration to see what it does to the database."
    return op(f"Custom operation `{kind}`", Signal("check", "custom-operation", message))


def _add_field(kind: str, column: str, model: str, definition: FieldDef | None) -> Operation:
    if definition is None:
        return Operation(kind, f"Add field {column}")
    summary = f"Add field {column} ({_brief(definition)})"
    if "ManyToMany" in definition.kind or definition.kind.endswith("Manager"):
        return Operation(kind, f"Add field {column} ({definition.kind}): a relation kept in a table of its own")
    if definition.kind == "GeneratedField":
        return Operation(kind, f"Add field {column}: a column the database computes")
    signals: list[Signal] = []
    has_default = any(key in definition.options for key in ("default", "db_default", "auto_now", "auto_now_add"))
    # Django writes an empty string into the new column of a text field that may be blank
    has_default = has_default or (definition.kind in _TEXTUAL and definition.flag("blank"))
    plain_column = definition.kind in _COLUMNS
    if plain_column and not definition.flag("null") and not has_default and not definition.flag("primary_key"):
        message = f"{column} is NOT NULL without a default: on PostgreSQL the migration fails if `{model}` has rows."
        signals.append(Signal("attention", "not-null-no-default", message))
    if definition.kind in _RELATIONS or definition.flag("unique") or definition.flag("db_index"):
        also = " and a foreign key" if definition.kind in _RELATIONS else ""
        message = f"Adds an index{also} on `{model}`: on PostgreSQL, writes wait while it is built on a large table."
        signals.append(Signal("check", "index-build", message))
    return Operation(kind, summary, signals)


def _alter_field(kind: str, column: str, model: str, before: FieldDef | None, after: FieldDef | None) -> Operation:
    if after is None or before is None:
        message = (
            f"The earlier definition of {column} could not be found, so what this changes in the table is unknown."
        )
        return Operation(
            kind,
            f"Alter field {column}" + (f" ({_brief(after)})" if after else ""),
            [Signal("check", "alters-column", message)],
        )
    changes: list[str] = []
    signals: list[Signal] = []
    if before.kind != after.kind:
        changes.append(f"type {before.kind} → {after.kind}")
        signals.append(
            Signal(
                "check",
                "changes-type",
                f"Changing the type of {column} may rewrite `{model}` and lock it while it does.",
            )
        )
    if before.target != after.target:
        changes.append(f"now points at {after.target}")
        signals.append(
            Signal("check", "constraint-build", f"The foreign key of {column} is rebuilt and every row checked.")
        )
    keys = sorted((set(before.options) | set(after.options)) - _PYTHON_ONLY)
    python_only = sorted(
        k
        for k in (set(before.options) | set(after.options)) & _PYTHON_ONLY
        if before.options.get(k) != after.options.get(k)
    )
    for key in keys:
        old, new = before.options.get(key), after.options.get(key)
        if key in _OFF_BY_DEFAULT and (old or "False") == (new or "False"):
            continue  # null=False written out is the same column as null left out
        if old == new:
            continue
        changes.append(f"{key} {_short(old)} → {_short(new)}")
        if key == "null" and new != "True":
            if "default" in after.options:
                message = f"Sets {column} NOT NULL: Django first writes the default into every row that has NULL (an UPDATE of `{model}`), then the table is scanned under a lock."
            else:
                message = f"Sets {column} NOT NULL: `{model}` is scanned under a lock, and it fails if a NULL exists."
            signals.append(Signal("check", "sets-not-null", message))
        elif key == "null":
            pass  # dropping NOT NULL is instant
        elif key in ("unique", "db_index", "primary_key") and new == "True":
            extra = " A unique index fails if existing values repeat." if key != "db_index" else ""
            signals.append(
                Signal(
                    "check", "index-build", f"Builds an index on {column}: writes to `{model}` wait meanwhile.{extra}"
                )
            )
        elif key in ("unique", "db_index", "primary_key"):
            pass  # an index or constraint is dropped
        elif key == "max_length" and _shorter(new, old):
            signals.append(
                Signal(
                    "check",
                    "shrinks-column",
                    f"Shortens {column} from {old} to {new}: it fails if a longer value exists.",
                )
            )
        elif key == "max_length":
            pass  # widening a varchar touches no row on PostgreSQL
        elif key == "db_column":
            signals.append(Signal("attention", "renames-column", f"Renames the column of {column}. {_OLD_CODE}"))
        elif key in ("max_digits", "decimal_places", "db_collation", "srid", "dim", "base_field", "size"):
            signals.append(
                Signal(
                    "check",
                    "changes-type",
                    f"Changing {key} of {column} may rewrite `{model}` and lock it while it does.",
                )
            )
        elif key == "db_default":
            pass
        else:
            signals.append(
                Signal(
                    "check",
                    "alters-column",
                    f"`{key}` of {column} changes; whether that touches the table depends on the field.",
                )
            )
    if not changes:
        only = ", ".join(python_only) if python_only else "nothing the database stores"
        return Operation(kind, f"Alter field {column}: {only} (no change to the table)")
    return Operation(kind, f"Alter field {column}: " + ", ".join(changes), signals)


def _run_sql(kind: str, args: dict[str, ast.expr]) -> Operation:
    value = args.get("sql")
    reverse = args.get("reverse_sql")
    one_way = reverse is None or (isinstance(reverse, ast.Constant) and reverse.value is None)
    texts: list[str] = []
    readable = value is not None
    for item in value.elts if isinstance(value, ast.List | ast.Tuple) else [value] if value is not None else []:
        if isinstance(item, ast.Tuple | ast.List) and item.elts:  # (sql, params)
            item = item.elts[0]
        if (literal := _text(item)) is not None:
            texts.append(literal)
        elif isinstance(item, ast.Attribute) and item.attr == "noop":
            continue
        else:
            readable = False
    operations = [o for text in texts for o in sql.describe(text)]
    signals = [signal for operation in operations for signal in operation.signals]
    if not readable:
        signals.append(
            Signal(
                "check", "unread-sql", "The SQL is built at run time and could not be read here: open the migration."
            )
        )
    if not operations and readable:
        return Operation(kind, "Run SQL: nothing on the way forward")
    summary = "Run SQL: " + ("; ".join(o.summary for o in operations[:4]) or "statement built at run time")
    if len(operations) > 4:
        summary += f"; and {len(operations) - 4} more"
    if one_way and not any(s.level == "attention" for s in signals):
        signals.append(Signal("info", "no-reverse", "It has no reverse SQL, so the migration cannot be rolled back."))
    return Operation(kind, summary, signals)


def _brief(definition: FieldDef) -> str:
    parts = [definition.kind]
    if definition.target:
        parts.append(f"to {definition.target}")
    if "max_length" in definition.options:
        parts.append(f"max_length {definition.options['max_length']}")
    parts.append("null" if definition.flag("null") else "not null")
    if "default" in definition.options or "db_default" in definition.options:
        parts.append("with a default")
    if definition.flag("unique"):
        parts.append("unique")
    return ", ".join(parts)


def _short(value: str | None, limit: int = 40) -> str:
    if value is None:
        return "(unset)"
    return value if len(value) <= limit else value[: limit - 1] + "…"


def _shorter(new: str | None, old: str | None) -> bool:
    after, before = _number(new), _number(old)
    return after is not None and before is not None and after < before


def _number(value: str | None) -> int | None:
    return int(value) if value is not None and re.fullmatch(r"\d+", value) else None


def _words(camel: str) -> str:
    return re.sub(r"(?<!^)(?=[A-Z])", " ", camel).lower()


def order(migrations: dict[str, Parsed], app: str) -> list[str]:
    """The migrations of ``app`` (name -> parsed) so that each comes after those it depends on."""
    remaining = dict(migrations)
    ordered: list[str] = []
    done: set[str] = set()
    while remaining:
        ready = sorted(
            name
            for name, parsed in remaining.items()
            if all(dep in done or dep not in migrations for a, dep in parsed.dependencies if a == app)
        )
        if not ready:  # a cycle: not something Django would accept; fall back to the names
            ready = sorted(remaining)
        for name in ready:
            ordered.append(name)
            done.add(name)
            del remaining[name]
    return ordered


def leaves(migrations: dict[str, Parsed], app: str) -> list[str]:
    """The migrations of ``app`` nothing else in the app builds on. More than one is a conflict.

    A squash stands in for the migrations it replaces for as long as both are in the tree: the
    replaced ones are not ends of their own, and what depends on one of them depends on the squash.
    """
    stands_for = {old: name for name, parsed in migrations.items() for a, old in parsed.replaces if a == app}
    live = {name: parsed for name, parsed in migrations.items() if name not in stands_for}
    depended_on = {stands_for.get(dep, dep) for parsed in live.values() for a, dep in parsed.dependencies if a == app}
    return sorted(name for name in live if name not in depended_on)


def label_of(migrations: dict[str, Parsed], directory: str) -> str:
    """The app label these migrations use for themselves, which need not be the directory's name."""
    counted: dict[str, int] = {}
    for parsed in migrations.values():
        for app, name in [*parsed.dependencies, *parsed.replaces]:
            if name in migrations:
                counted[app] = counted.get(app, 0) + 1
    if not counted:
        return directory
    return max(sorted(counted), key=lambda app: (counted[app], app == directory))
