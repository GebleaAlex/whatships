"""What a piece of SQL does to a schema, statement by statement.

This is not a SQL parser and does not need to be one. A migration is read for a short list of
things that matter when it meets a table with rows in it and an application still running the
previous code: data that goes away, names that change, and work whose duration depends on the
size of the table. Everything else is listed for the record.

Where the dialects disagree about what the text even is (whether a backslash escapes a quote),
both readings are taken and whatever either finds is reported: missing a ``DROP TABLE`` costs
more than naming one twice.
"""

from __future__ import annotations

import re

from ..model import Level, Operation, Signal

_NAME = r'(?:"[^"]+"|`[^`]+`|\[[^\]]+\]|[\w$]+)(?:\s*\.\s*(?:"[^"]+"|`[^`]+`|\[[^\]]+\]|[\w$]+))*'
_IF_EXISTS = r"(?:IF\s+(?:NOT\s+)?EXISTS\s+)?"
_DOLLAR = re.compile(r"\$(?:[A-Za-z_][A-Za-z_0-9]*)?\$")
# Where a new statement begins even without a semicolon before it (T-SQL is written that way).
_STARTS = re.compile(
    r"(?:DROP\s+(?:TABLE|INDEX|SCHEMA|DATABASE|VIEW)|TRUNCATE|ALTER\s+TABLE|CREATE\s+(?:UNIQUE\s+)?(?:TABLE|INDEX)"
    r"|DELETE|INSERT\s+INTO|UPDATE\s+[\w.\"`\[\]]+\s+SET)\b",
    re.IGNORECASE,
)
_BATCH = re.compile(r"GO[ \t]*(?:\r?\n|$)", re.IGNORECASE)  # the batch separator of SQL Server tools
_DELIMITER = re.compile(r"DELIMITER[ \t]+(\S+)[ \t]*(?:\r?\n|$)", re.IGNORECASE)  # the mysql client's
# A statement that carries a body of other statements: what is inside is defined, not run.
_DEFINES = re.compile(
    r"\s*(?:CREATE|ALTER)\s+(?:OR\s+(?:REPLACE|ALTER)\s+)?(?:DEFINER\s*=\s*\S+\s+)?(?:FUNCTION|PROCEDURE|PROC|TRIGGER|RULE|EVENT)\b",
    re.IGNORECASE,
)
_ALTER_ONLY = re.compile(rf"\s*ALTER\s+TABLE\s+{_IF_EXISTS}(?:ONLY\s+)?{_NAME}\s*$", re.IGNORECASE)
_WORD = re.compile(r"[A-Za-z_]\w*")
_NOT_A_BLOCK = re.compile(r"\s*(?:(?:TRAN|TRANSACTION|WORK|DISTRIBUTED)\b|;|$)", re.IGNORECASE)
_END = re.compile(r"END(?:\s+(IF|LOOP|WHILE|REPEAT|FOR|CASE)\b)?", re.IGNORECASE)
_HEAD = 240  # characters of a statement kept to tell what kind it is
_OLD_CODE = "Code still running against the old name `{}` fails until every instance runs the new version."


def split_statements(sql: str, *, backslash_escapes: bool = False) -> list[str]:
    """``sql`` as statements, without comments. Quotes and dollar-quoted bodies are kept whole.

    In standard SQL (and PostgreSQL) a backslash is an ordinary character inside a string; MySQL
    and ``E'...'`` strings read it as an escape. ``backslash_escapes`` picks the second reading.

    The body of a procedure, function or trigger stays in the statement that defines it: its
    semicolons end nothing, between ``BEGIN`` and ``END`` or up to the next ``GO``.
    """
    statements: list[str] = []
    current: list[str] = []
    head = ""  # the start of the statement being collected
    last = ""  # its last character that is not a blank
    index, length, depth, blocks = 0, len(sql), 0, 0
    line_start = True  # only blanks since the last line break
    delimiter = ";"
    in_batches = re.search(r"(?im)^[ \t]*GO[ \t]*$", sql) is not None
    conditional = 0  # inside a MySQL /*! ... */ comment, which the server runs

    def add(piece: str) -> None:
        nonlocal head, last
        current.append(piece)
        if len(head) < _HEAD:
            head += piece
        stripped = piece.rstrip()
        if stripped:
            last = stripped[-1]

    def flush() -> None:
        nonlocal current, depth, blocks, head, last
        statements.append("".join(current))
        current, depth, blocks, head, last = [], 0, 0, "", ""

    def defines() -> bool:
        return _DEFINES.match(head) is not None

    while index < length:
        char = sql[index]
        if line_start and depth == 0 and not char.isspace():
            if batch := _BATCH.match(sql, index):
                flush()
                index = batch.end()
                continue
            if changed := _DELIMITER.match(sql, index):
                flush()
                delimiter = changed.group(1)
                index = changed.end()
                continue
            if char == "#":  # MySQL's other comment
                end = sql.find("\n", index)
                index = length if end == -1 else end
                continue
            # a line that begins like a statement begins one, unless what came before is unfinished:
            # the actions of one ALTER TABLE, each on a line of its own, are one statement
            unfinished = last == "," or (len(head) < _HEAD and _ALTER_ONLY.match(head) is not None)
            if last and blocks == 0 and not unfinished and _STARTS.match(sql, index) and not defines():
                flush()
        if char == "\n":
            line_start = True
        elif not char.isspace():
            line_start = False

        if sql.startswith("--", index):
            end = sql.find("\n", index)
            index = length if end == -1 else end
        elif sql.startswith("/*!", index):  # MySQL runs what is inside: read it as SQL
            marker = re.compile(r"/\*!\d*").match(sql, index)
            index = marker.end() if marker else index + 3
            conditional += 1
            add(" ")
        elif conditional and sql.startswith("*/", index):
            conditional -= 1
            index += 2
            add(" ")
        elif sql.startswith("/*", index):
            end = sql.find("*/", index + 2)
            index = length if end == -1 else end + 2
            add(" ")
        elif char in "'\"`":
            prefixed = index > 0 and sql[index - 1] in "eE" and not sql[index - 2 : index - 1].isalnum()
            escaped = (backslash_escapes and char != "`") or (prefixed and char == "'")
            end = index + 1
            while end < length:
                if escaped and sql[end] == "\\" and end + 1 < length:
                    end += 2
                elif sql[end] == char:
                    if end + 1 < length and sql[end + 1] == char:  # a doubled quote is the quote itself
                        end += 2
                        continue
                    break
                else:
                    end += 1
            add(sql[index : end + 1])
            index = end + 1
        elif char == "$" and (tag := _DOLLAR.match(sql, index)):
            end = sql.find(tag.group(0), tag.end())
            end = length if end == -1 else end + len(tag.group(0))
            add(sql[index:end])
            index = end
        elif sql.startswith(delimiter, index):
            if blocks > 0 or (in_batches and defines()):
                add(delimiter)  # the body's own: it ends nothing
            else:
                flush()
            index += len(delimiter)
        elif (char.isalpha() or char == "_") and (word := _WORD.match(sql, index)):
            name = word.group(0).upper()
            end = word.end()
            if name in ("BEGIN", "CASE", "END") and defines():
                if name == "END" and (closing := _END.match(sql, index)):
                    end = closing.end()
                    if (closing.group(1) or "").upper() in ("", "CASE"):
                        blocks = max(0, blocks - 1)
                elif name == "CASE" or not _NOT_A_BLOCK.match(sql, end):
                    blocks += 1
            add(sql[index:end])
            index = end
        else:
            if char == "(":
                depth += 1
            elif char == ")":
                depth = max(0, depth - 1)
            add(char)
            index += 1
    flush()
    return [" ".join(statement.split()) for statement in statements if statement.strip()]


def _bare(statement: str) -> str:
    """The statement with the contents of its strings blanked, so a keyword inside a string is not read."""
    return re.sub(r"'(?:[^']|'')*'|\$(?:[A-Za-z_]\w*)?\$.*?\$(?:[A-Za-z_]\w*)?\$", "''", statement, flags=re.DOTALL)


def _shown(bare: str) -> str:
    """A statement as it may be quoted in a report: its string literals are blank, whatever quotes them."""
    return re.sub(
        r'(?i)\b(PASSWORD|IDENTIFIED\s+BY|IDENTIFIED\s+WITH\s+\w+\s+(?:BY|AS)|SECRET|TOKEN|KEY)(\s*=?\s*)"[^"]*"',
        r'\1\2""',
        bare,
    )


def _clean(name: str) -> str:
    return re.sub(r'["`\[\]]', "", name).replace(" ", "")


def _split_top_level(text: str) -> list[str]:
    """Split on commas that are not inside parentheses: the actions of one ALTER TABLE."""
    parts, depth, start = [], 0, 0
    for index, char in enumerate(text):
        if char == "(":
            depth += 1
        elif char == ")":
            depth = max(0, depth - 1)
        elif char == "," and depth == 0:
            parts.append(text[start:index])
            start = index + 1
    parts.append(text[start:])
    return [part.strip() for part in parts if part.strip()]


def describe(sql: str, new_tables: set[str] | None = None) -> list[Operation]:
    """One operation per statement of ``sql`` (more when a statement does several things).

    ``new_tables`` collects the tables created along the way, by their full name. A table this
    promotion creates is empty and nothing on production uses it yet, so an index on it, a NOT
    NULL column or even dropping it again is nothing to watch for.
    """
    created = new_tables if new_tables is not None else set()
    operations: list[Operation] = []
    for statement in split_statements(sql):
        for operation in _statement(statement):
            if operation.kind == "CREATE TABLE" and operation.table:
                created.add(operation.table)
            elif operation.table and operation.table in created:
                operation.signals = []
            operations.append(operation)
    if "\\" in sql:
        # the other reading of a backslash: anything it finds that the first did not is said too
        seen = {(o.kind, o.summary) for o in operations}
        for statement in split_statements(sql, backslash_escapes=True):
            for operation in _statement(statement):
                known = (operation.kind, operation.summary) in seen or operation.table in created
                if operation.signals and not known:
                    operations.append(operation)
    return operations


def _names(text: str) -> list[str]:
    """The table names of a comma-separated list at the start of ``text``."""
    names = []
    for part in _split_top_level(text):
        found = re.match(rf"(?:ONLY\s+)?({_NAME})", part, re.IGNORECASE)
        if not found:
            break
        names.append(_clean(found.group(1)))
    return names


def _statement(statement: str) -> list[Operation]:
    bare = _bare(statement)
    quoted = _shorten(_shown(bare))  # the statement for a summary: never with what its strings hold

    def found(pattern: str) -> re.Match[str] | None:
        return re.match(pattern, bare, re.IGNORECASE)

    def has_where() -> bool:
        return re.search(r"\bWHERE\b", bare, re.IGNORECASE) is not None

    if match := found(rf"DROP\s+TABLE\s+{_IF_EXISTS}(.+)$"):
        return [
            _op(
                "DROP TABLE",
                f"Drop table `{table}`",
                "attention",
                "drops-table",
                f"Drops `{table}` with its data.",
                table,
            )
            for table in _names(match.group(1)) or ["?"]
        ]
    if match := found(rf"DROP\s+(SCHEMA|DATABASE)\s+{_IF_EXISTS}({_NAME})"):
        what, name = match.group(1).lower(), _clean(match.group(2))
        message = f"Drops the {what} `{name}` and everything in it."
        return [_op(f"DROP {what.upper()}", f"Drop {what} `{name}`", "attention", "drops-schema", message)]
    if match := found(r"TRUNCATE\s+(?:TABLE\s+)?(.+)$"):
        return [
            _op("TRUNCATE", f"Truncate `{table}`", "attention", "truncates", f"Deletes every row of `{table}`.", table)
            for table in _names(match.group(1)) or ["?"]
        ]
    if match := found(rf"DROP\s+INDEX\s+(CONCURRENTLY\s+)?{_IF_EXISTS}({_NAME})"):
        index = _clean(match.group(2))
        return [_op("DROP INDEX", f"Drop index `{index}`" + (" concurrently" if match.group(1) else ""))]
    if match := found(r"DROP\s+(MATERIALIZED\s+VIEW|VIEW|SEQUENCE|TYPE|FUNCTION|PROCEDURE|TRIGGER|EXTENSION)\b"):
        if re.search(r"\bCASCADE\b", bare, re.IGNORECASE):
            message = "With CASCADE, whatever depends on it is dropped too: columns of that type, views, tables of an extension."
            return [_op(f"DROP {match.group(1).upper()}", quoted, "check", "drops-dependents", message)]
        return [_op(f"DROP {match.group(1).upper()}", quoted)]
    if match := found(
        rf"DELETE\s+(?:(?:LOW_PRIORITY|QUICK|IGNORE)\s+)*(?:(?!FROM\b){_NAME}(?:\s*,\s*{_NAME})*\s+)?FROM\s+(?:ONLY\s+)?({_NAME})"
    ):
        return [_delete(_clean(match.group(1)), has_where())]
    if match := found(rf"DELETE\s+(?:TOP\s*\([^)]*\)\s*)?(?!FROM\b)({_NAME})\s*(?:WHERE\b|OUTPUT\b|WITH\b|$)"):
        return [_delete(_clean(match.group(1)), has_where())]  # T-SQL leaves the FROM out
    if match := found(rf"UPDATE\s+(?:ONLY\s+)?({_NAME})\s+SET\b"):
        return [_update(_clean(match.group(1)), has_where())]
    if found(r"IF\b") and (inner := _STARTS.search(bare, 2)):
        # T-SQL: IF <condition> <statement>, on one line. What it guards is what it does; a table
        # created only when it is missing is not known to be new.
        guarded = _statement(bare[inner.start() :])
        for operation in guarded:
            if operation.kind == "CREATE TABLE":
                operation.kind = "CREATE TABLE IF NOT EXISTS"
        return guarded
    if match := found(
        rf"CREATE\s+(UNIQUE\s+)?INDEX\s+(CONCURRENTLY\s+)?{_IF_EXISTS}(?:({_NAME})\s+)?ON\s+(?:ONLY\s+)?({_NAME})"
    ):
        unique, concurrently, index, table = match.group(1), match.group(2), match.group(3), _clean(match.group(4))
        label = (
            f"Create {'unique ' if unique else ''}index" + (f" `{_clean(index)}`" if index else "") + f" on `{table}`"
        )
        if concurrently:
            return [_op("CREATE INDEX", label + " concurrently", table=table)]
        message = f"On PostgreSQL, building an index on `{table}` blocks writes to it until it is done, unless it is built CONCURRENTLY."
        return [_op("CREATE INDEX", label, "check", "index-build", message, table)]
    if match := found(rf"ALTER\s+TABLE\s+{_IF_EXISTS}(?:ONLY\s+)?({_NAME})\s+(.*)$"):
        table = _clean(match.group(1))
        written: list[str] = []
        for action in _split_top_level(match.group(2)):
            several = re.match(r"DROP\s*\(([^()]*)\)\s*$", action, re.IGNORECASE)  # Oracle: DROP (a, b)
            if several:
                written += [f"DROP COLUMN {name.strip()}" for name in several.group(1).split(",") if name.strip()]
            elif written and re.fullmatch(_NAME, action) and re.match(r"DROP\s+COLUMN\b", written[-1], re.IGNORECASE):
                written.append(f"DROP COLUMN {action}")  # SQL Server: DROP COLUMN a, b
            else:
                written.append(action)
        actions = [_alter_action(table, action) for action in written]
        return actions or [_op("ALTER TABLE", quoted, table=table)]
    if match := found(rf"ALTER\s+INDEX\s+{_IF_EXISTS}({_NAME})\s+RENAME\s+TO\s+({_NAME})"):
        return [_op("ALTER INDEX", f"Rename index `{_clean(match.group(1))}` to `{_clean(match.group(2))}`")]
    if found(rf"RENAME\s+TABLE\s+{_NAME}\s+TO\s+{_NAME}"):
        renames = []
        for pair in re.finditer(rf"({_NAME})\s+TO\s+({_NAME})", bare[bare.upper().index("TABLE") + 5 :], re.IGNORECASE):
            old, new = _clean(pair.group(1)), _clean(pair.group(2))
            summary = f"Rename table `{old}` to `{new}`"
            renames.append(_op("RENAME TABLE", summary, "attention", "renames-table", _OLD_CODE.format(old), old))
        return renames
    if found(r"DROP\s+OWNED\b") or (found(r"DROP\b") and re.search(r"\bCASCADE\b", bare, re.IGNORECASE)):
        message = "Drops this and, with CASCADE or OWNED, whatever depends on it or belongs to it: tables and columns included."
        return [_op("DROP", quoted, "check", "drops-dependents", message)]
    if match := found(
        rf"CREATE\s+(?:(?:GLOBAL\s+|LOCAL\s+)?(?:TEMP|TEMPORARY|UNLOGGED)\s+)?TABLE\s+(IF\s+NOT\s+EXISTS\s+)?({_NAME})"
    ):
        table = _clean(match.group(2))
        if match.group(1):  # it may be there already, with rows in it: not known to be new
            return [_op("CREATE TABLE IF NOT EXISTS", f"Create table `{table}` if it is not there")]
        return [_op("CREATE TABLE", f"Create table `{table}`", table=table)]
    if found(r"VACUUM\s+FULL\b|CLUSTER\b"):
        message = "Rewrites the table under an exclusive lock: nothing can read or write it meanwhile."
        return [_op(bare.split()[0].upper(), quoted, "check", "rewrites-table", message)]
    if found(r"REINDEX\b(?!\s+(?:\(|\w+\s+CONCURRENTLY))"):
        message = "Rebuilds indexes while blocking writes to the table and the queries that would use them."
        return [_op("REINDEX", quoted, "check", "rewrites-table", message)]
    if found(r"LOCK\s+TABLE\b"):
        return [_op("LOCK", quoted, "check", "locks-table", "Takes an explicit table lock.")]
    if found(r"DO\b"):
        return [_block(statement)]
    if found(r"WITH\b"):
        return _with(statement, bare)
    if _DEFINES.match(bare):
        two = re.match(r"(\w+(?:\s+OR\s+\w+)?\s+\w+)", bare)
        return [_op(" ".join((two.group(1) if two else "CREATE").upper().split()), quoted)]
    keywords = "INSERT|CREATE|ALTER|GRANT|REVOKE|COMMENT|SET|BEGIN|COMMIT|START|SELECT|CALL|EXEC|EXECUTE|USE|DELIMITER"
    if match := found(rf"({keywords})\b"):
        keyword = match.group(1).upper()
        two = re.match(r"(\w+\s+(?:OR\s+REPLACE\s+)?(?:MATERIALIZED\s+)?\w+)", bare)
        kind = " ".join(two.group(1).upper().split()) if two and keyword in ("CREATE", "ALTER") else keyword
        if keyword in ("CALL", "EXEC", "EXECUTE"):
            message = "Runs a stored procedure: what it does to the data is not in this file."
            return [_op(keyword, quoted, "check", "unread-sql", message)]
        quiet = ("BEGIN", "COMMIT", "START", "SET", "USE", "DELIMITER")
        return [] if keyword in quiet else [_op(kind, quoted)]
    return [_op("SQL", quoted)]


def _delete(table: str, where: bool) -> Operation:
    if not where:
        message = f"Deletes every row of `{table}`: there is no WHERE."
        return _op("DELETE", f"Delete all rows of `{table}`", "attention", "deletes-all", message, table)
    message = f"Deletes rows of `{table}`; how long it takes depends on how many match."
    return _op("DELETE", f"Delete rows from `{table}`", "check", "deletes-rows", message, table)


def _update(table: str, where: bool) -> Operation:
    if not where:
        message = (
            f"Rewrites every row of `{table}` in one statement: there is no WHERE. "
            "On a large table that is a long transaction holding row locks."
        )
        return _op("UPDATE", f"Update all rows of `{table}`", "check", "updates-all", message, table)
    return _op("UPDATE", f"Update rows of `{table}`", "check", "updates-rows", f"Changes data in `{table}`.", table)


def _block(statement: str) -> Operation:
    """A ``DO`` block runs its body there and then, so what the body does is what the migration does."""
    dollar = re.search(r"\$((?:[A-Za-z_]\w*)?)\$(.*)\$\1\$", statement, re.DOTALL)
    quoted = re.search(r"'((?:[^']|'')*)'", statement)
    if dollar is None and quoted is None:
        message = "Runs a block of procedural code that could not be read here: open the migration."
        return _op("DO", "Run a block of code", "check", "unread-sql", message)
    text = dollar.group(2) if dollar is not None else quoted.group(1).replace("''", "'")  # type: ignore[union-attr]
    # the statements of the body, without the procedural words around them
    text = re.sub(
        r"\b(?:DECLARE|BEGIN|END(?:\s+(?:IF|LOOP|CASE))?|THEN|ELSE|ELSIF|LOOP|EXCEPTION)\b",
        ";",
        text,
        flags=re.IGNORECASE,
    )
    inner = [o for o in describe(text) if o.signals or o.kind not in ("SQL", "DO", "WITH")]
    signals = [signal for operation in inner for signal in operation.signals]
    if not signals:
        # nothing recognised inside is not the same as nothing done: procedural code can build its SQL
        message = "Runs procedural code; it was read for the usual statements and none was recognised."
        signals = [Signal("check", "unread-sql", message)]
    summary = "Run a block of code" + (": " + "; ".join(o.summary for o in inner[:4]) if inner else "")
    return Operation("DO", summary + (f"; and {len(inner) - 4} more" if len(inner) > 4 else ""), signals)


def _with(statement: str, bare: str) -> list[Operation]:
    """A ``WITH`` query can delete and update in its parts; each such part counts for what it does."""
    found: list[Operation] = []
    for match in re.finditer(rf"\b(DELETE\s+FROM|UPDATE)\s+(?:ONLY\s+)?({_NAME})(\s+SET\b)?", bare, re.IGNORECASE):
        keyword = match.group(1).upper().split()[0]
        if keyword == "UPDATE" and not match.group(3):
            continue
        depth, end = 0, len(bare)
        for position in range(match.end(), len(bare)):  # this part ends where its parenthesis closes
            if bare[position] == "(":
                depth += 1
            elif bare[position] == ")":
                if depth == 0:
                    end = position
                    break
                depth -= 1
        where = re.search(r"\bWHERE\b", bare[match.end() : end], re.IGNORECASE) is not None
        table = _clean(match.group(2))
        found.append(_delete(table, where) if keyword == "DELETE" else _update(table, where))
    return found or [_op("WITH", _shorten(_shown(bare)))]


def _alter_action(table: str, action: str) -> Operation:
    def found(pattern: str) -> re.Match[str] | None:
        return re.match(pattern, action, re.IGNORECASE)

    if match := found(rf"(DROP|TRUNCATE)\s+PARTITION\s+({_NAME})"):
        verb, partition = match.group(1), _clean(match.group(2))
        summary = f"{verb.capitalize()} partition `{partition}` of `{table}`"
        message = f"Removes the rows of partition `{partition}` of `{table}`."
        return _op(f"{verb.upper()} PARTITION", summary, "attention", "drops-partition", message, table)
    if found(r"(ATTACH|DETACH|ADD|REORGANIZE)\s+PARTITION\b"):
        return _op("ALTER TABLE", f"On `{table}`: {_shorten(action).lower()}", table=table)
    not_a_column = r"(?!CONSTRAINT\b|INDEX\b|KEY\b|PRIMARY\b|FOREIGN\b|CHECK\b|UNIQUE\b|FULLTEXT\b|SPATIAL\b)"
    if match := found(rf"DROP\s+(?:COLUMN\s+)?{_IF_EXISTS}{not_a_column}({_NAME})"):
        column = _clean(match.group(1))
        message = f"Drops `{table}.{column}` with its data; production code that still reads it fails."
        return _op("DROP COLUMN", f"Drop column `{table}.{column}`", "attention", "drops-column", message, table)
    if match := found(rf"RENAME\s+(?:TO|AS)\s+({_NAME})") or found(
        rf"RENAME\s+(?!COLUMN\b|INDEX\b|KEY\b|CONSTRAINT\b)({_NAME})\s*$"
    ):
        new = _clean(match.group(1))
        summary = f"Rename table `{table}` to `{new}`"
        return _op("RENAME TABLE", summary, "attention", "renames-table", _OLD_CODE.format(table), table)
    if match := found(rf"SET\s+SCHEMA\s+({_NAME})"):
        summary = f"Move table `{table}` to schema `{_clean(match.group(1))}`"
        return _op("RENAME TABLE", summary, "attention", "renames-table", _OLD_CODE.format(table), table)
    if match := found(rf"RENAME\s+(?:COLUMN\s+)?({_NAME})\s+TO\s+({_NAME})"):
        old, new = _clean(match.group(1)), _clean(match.group(2))
        summary = f"Rename column `{table}.{old}` to `{new}`"
        return _op("RENAME COLUMN", summary, "attention", "renames-column", _OLD_CODE.format(f"{table}.{old}"), table)
    if match := found(rf"CHANGE\s+(?:COLUMN\s+)?({_NAME})\s+({_NAME})"):  # MySQL: rename and redefine
        old, new = _clean(match.group(1)), _clean(match.group(2))
        if old != new:
            summary = f"Rename column `{table}.{old}` to `{new}`"
            return _op(
                "RENAME COLUMN", summary, "attention", "renames-column", _OLD_CODE.format(f"{table}.{old}"), table
            )
        message = f"Redefines `{table}.{old}`: may rewrite the table and lock it while it does."
        return _op("ALTER COLUMN", f"Change column `{table}.{old}`", "check", "changes-type", message, table)
    if match := found(rf"ADD\s+(?:COLUMN\s+)?{_IF_EXISTS}{not_a_column}({_NAME})\s+(.*)$"):
        column, rest = _clean(match.group(1)), match.group(2)
        summary = f"Add column `{table}.{column}`"
        not_null = re.search(r"\bNOT\s+NULL\b", rest, re.IGNORECASE)
        generated = r"\b(DEFAULT|GENERATED|SERIAL|BIGSERIAL|SMALLSERIAL|AUTO_INCREMENT|IDENTITY)\b"
        if not_null and not re.search(generated, rest, re.IGNORECASE):
            message = (
                f"`{table}.{column}` is NOT NULL without a default: on PostgreSQL and SQL Server the statement "
                f"fails if `{table}` has rows (MySQL fills in a default of its own)."
            )
            return _op(
                "ADD COLUMN", summary + " (NOT NULL, no default)", "attention", "not-null-no-default", message, table
            )
        if re.search(r"\b(UNIQUE|PRIMARY\s+KEY|REFERENCES)\b", rest, re.IGNORECASE):
            message = f"Adds `{table}.{column}` with a constraint that is checked or indexed under a lock on `{table}`."
            return _op("ADD COLUMN", summary + " with a constraint", "check", "constraint-build", message, table)
        return _op("ADD COLUMN", summary, table=table)
    if match := found(rf"(?:ALTER|MODIFY)\s+(?:COLUMN\s+)?({_NAME})\s*(.*)$"):
        column, rest = _clean(match.group(1)), match.group(2)
        name = f"`{table}.{column}`"
        if re.match(r"(SET\s+DATA\s+)?TYPE\b", rest, re.IGNORECASE) or action.upper().startswith("MODIFY"):
            message = f"Changing the type of {name} may rewrite `{table}` and lock it while it does."
            return _op("ALTER COLUMN", f"Change the type of {name}", "check", "changes-type", message, table)
        if re.match(r"SET\s+NOT\s+NULL\b", rest, re.IGNORECASE):
            message = f"Scans `{table}` under a lock to check {name} has no NULLs, and fails if it finds one."
            return _op("ALTER COLUMN", f"Set {name} NOT NULL", "check", "sets-not-null", message, table)
        return _op("ALTER COLUMN", f"Alter {name}: {rest.lower()}"[:120], table=table)
    if match := found(rf"ADD\s+(?:CONSTRAINT\s+({_NAME})\s+)?(FOREIGN\s+KEY|UNIQUE|PRIMARY\s+KEY|CHECK|EXCLUDE)\b"):
        kind = " ".join(match.group(2).upper().split())
        name = f" `{_clean(match.group(1))}`" if match.group(1) else ""
        summary = f"Add {kind.lower()} constraint{name} on `{table}`"
        if re.search(r"\bNOT\s+VALID\b", action, re.IGNORECASE):
            return _op("ADD CONSTRAINT", summary + " (not valid yet)", table=table)
        if kind in ("FOREIGN KEY", "CHECK"):
            message = f"Checks every row of `{table}` under a lock (PostgreSQL: add it NOT VALID, then VALIDATE)."
        else:
            message = f"Builds an index on `{table}` under a lock, and fails if existing rows break the rule."
        return _op("ADD CONSTRAINT", summary, "check", "constraint-build", message, table)
    if found(r"ADD\s+(UNIQUE\s+|FULLTEXT\s+|SPATIAL\s+)?(?:INDEX|KEY)\b"):
        message = f"Building an index on `{table}` may block writes to it until it is done, depending on the engine."
        return _op("CREATE INDEX", f"Add index on `{table}`", "check", "index-build", message, table)
    if found(r"DROP\s+(CONSTRAINT|INDEX|KEY|PRIMARY\s+KEY|FOREIGN\s+KEY|CHECK)\b"):
        return _op("DROP CONSTRAINT", f"On `{table}`: {_shorten(action).lower()}", table=table)
    return _op("ALTER TABLE", f"On `{table}`: {_shorten(action)}", table=table)


def _op(
    kind: str, summary: str, level: Level | None = None, code: str = "", message: str = "", table: str | None = None
) -> Operation:
    signals = [Signal(level, code, message)] if level else []
    return Operation(kind, summary, signals, table.lower() if table else None)


def _shorten(text: str, limit: int = 110) -> str:
    text = " ".join(text.split())
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"
