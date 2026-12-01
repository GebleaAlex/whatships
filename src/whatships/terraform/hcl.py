"""Just enough of HCL to compare two versions of a Terraform configuration.

Expressions are never evaluated: a diff needs to know that ``instance_class`` went from one piece
of text to another, not what either means. What has to be exact is the structure, so that a brace
inside a string, a heredoc or a comment is not taken for the end of a block:

* comments: ``#``, ``//`` and ``/* */``;
* strings with escapes and ``${ }`` templates, which may hold strings of their own;
* heredocs, ``<<EOT`` and ``<<-EOT``;
* brackets of every kind, across lines.
"""

from __future__ import annotations

import re
from bisect import bisect_right
from dataclasses import dataclass, field

_IDENTIFIER = re.compile(r"[^\W\d][\w\-]*")
_HEREDOC = re.compile(r"<<-?\s*([^\W\d][\w\-]*)[ \t]*\r?\n")
_NESTING = 60  # strings inside templates inside strings; past this the text is not a configuration


class HclError(ValueError):
    """The text is not HCL as far as this reader can tell; the message says where."""


@dataclass(slots=True)
class Block:
    type: str
    labels: list[str] = field(default_factory=list)
    attributes: dict[str, str] = field(default_factory=dict)  # name -> expression, as normalised text
    blocks: list[Block] = field(default_factory=list)
    line: int = 0


def parse(text: str) -> Block:
    """The whole file as one unnamed block: its top-level attributes and blocks."""
    reader = _Reader(text)
    root = Block("")
    try:
        reader.body(root, top=True)
    except RecursionError:
        raise reader.fail("nested too deeply") from None
    return root


def string_end(text: str, start: int, depth: int = 0) -> int:
    """The position after the closing quote of the string starting at ``start``."""
    if depth > _NESTING:
        raise HclError("strings and templates nested too deeply")
    position = start + 1
    while position < len(text):
        char = text[position]
        if char == "\\":
            position += 2
        elif char == '"':
            return position + 1
        elif text.startswith(("${", "%{"), position) and not text.startswith(("$${", "%%{"), position - 1):
            position = _template_end(text, position + 2, depth + 1)
        elif char == "\n":
            break  # an unclosed string ends with its line rather than swallowing the file
        else:
            position += 1
    return min(position, len(text))


def _template_end(text: str, start: int, depth: int) -> int:
    """The position after the ``}`` that closes a ``${`` or ``%{`` opened just before ``start``."""
    position, open_braces = start, 1
    while position < len(text) and open_braces:
        char = text[position]
        if char == '"':
            position = string_end(text, position, depth)
            continue
        if char == "{":
            open_braces += 1
        elif char == "}":
            open_braces -= 1
        position += 1
    return position


class _Reader:
    def __init__(self, text: str) -> None:
        self.text = text.removeprefix("\ufeff").replace("\r\n", "\n")
        self.position = 0
        self.depth = 0
        self.lines = [match.start() for match in re.finditer("\n", self.text)]

    def line(self) -> int:
        return bisect_right(self.lines, self.position - 1) + 1

    def fail(self, what: str) -> HclError:
        return HclError(f"line {self.line()}: {what}")

    # -- skipping ----------------------------------------------------------------------------

    def comment_end(self, position: int) -> int | None:
        """Where the comment starting at ``position`` ends, or ``None`` when there is none there."""
        text = self.text
        if text.startswith("#", position) or text.startswith("//", position):
            end = text.find("\n", position)
            return len(text) if end == -1 else end
        if text.startswith("/*", position):
            end = text.find("*/", position + 2)
            return len(text) if end == -1 else end + 2
        return None

    def skip(self, *, newlines: bool = True) -> None:
        text = self.text
        while self.position < len(text):
            char = text[self.position]
            if char in " \t" or (newlines and char == "\n") or (newlines and char in ",;"):
                self.position += 1
            elif (end := self.comment_end(self.position)) is not None:
                self.position = end
            else:
                return

    # -- structure ---------------------------------------------------------------------------

    def body(self, block: Block, *, top: bool = False) -> None:
        """Read attributes and nested blocks until the closing brace (or the end, at the top)."""
        self.depth += 1
        if self.depth > 200:
            raise self.fail("blocks nested too deeply")
        text = self.text
        while True:
            self.skip()
            if self.position >= len(text):
                if top:
                    break
                raise self.fail("a block is not closed")
            if text[self.position] == "}":
                if top:
                    raise self.fail("a closing brace without a block")
                self.position += 1
                break
            line = self.line()
            name = self.name()
            self.skip(newlines=False)
            if self.position < len(text) and text[self.position] in "=:" and not text.startswith("==", self.position):
                self.position += 1
                block.attributes[name] = self.expression()
                continue
            labels: list[str] = []
            while self.position < len(text) and text[self.position] != "{":
                if text[self.position] == "\n":
                    raise self.fail(f"expected = or {{ after {name!r}")
                labels.append(self.name())
                self.skip(newlines=False)
            if self.position >= len(text):
                raise self.fail(f"expected = or {{ after {name!r}")
            self.position += 1  # the opening brace
            child = Block(name, labels, line=line)
            self.body(child)
            block.blocks.append(child)
        self.depth -= 1

    def name(self) -> str:
        """An identifier, or a quoted label."""
        text = self.text
        if self.position < len(text) and text[self.position] == '"':
            end = self.string_end(self.position)
            value = text[self.position + 1 : end - 1]
            self.position = end
            return value
        found = _IDENTIFIER.match(text, self.position)
        if not found:
            raise self.fail(f"unexpected {text[self.position : self.position + 10]!r}")
        self.position = found.end()
        return found.group(0)

    def string_end(self, start: int) -> int:
        try:
            return string_end(self.text, start)
        except HclError as error:
            raise self.fail(str(error)) from None

    def expression(self) -> str:
        """An expression up to the end of its line, or further while a bracket is open."""
        text = self.text
        self.skip(newlines=False)
        pieces: list[str] = []
        depth = 0
        while self.position < len(text):
            char = text[self.position]
            if (end := self.comment_end(self.position)) is not None:
                self.position = end
                continue
            if char == '"':
                end = self.string_end(self.position)
                pieces.append(text[self.position : end])
                self.position = end
                continue
            if char == "<" and (heredoc := _HEREDOC.match(text, self.position)):
                closing = re.compile(rf"^[ \t]*{re.escape(heredoc.group(1))}[ \t]*$", re.MULTILINE)
                found = closing.search(text, heredoc.end())
                end = found.end() if found else len(text)
                pieces.append(text[self.position : end])
                self.position = end
                continue
            if char in "([{":
                depth += 1
            elif char in ")]}":
                if depth == 0:
                    break  # the brace of the enclosing block, on the same line
                depth -= 1
            elif char in "\n," and depth == 0:
                break  # a comma outside brackets only separates the entries of an object written on one line
            pieces.append(char)
            self.position += 1
        try:
            return normalise("".join(pieces))
        except HclError as error:
            raise self.fail(str(error)) from None


# The pieces an expression is made of, longest first where one starts like another.
_TOKEN = re.compile(
    r"(?P<newline>\n)|(?P<space>[^\S\n]+)"
    r"|(?P<operator>\.\.\.|==|!=|<=|>=|&&|\|\||=>|[?:+\-*/%<>!=.])"
    r"|(?P<bracket>[()\[\]{},])"
    r"|(?P<word>[^\W\d][\w\-]*|\d\w*)"
    r"|(?P<other>.)",
    re.DOTALL,
)
_UNARY = {"!", "-"}
_VALUE_END = frozenset(")]}")


def _tokens(expression: str) -> list[tuple[str, str]]:
    """``(kind, text)`` for every piece of ``expression``; strings are one piece each, kept as written."""
    found: list[tuple[str, str]] = []
    position = 0
    while position < len(expression):
        if expression[position] == '"':
            end = string_end(expression, position)
            found.append(("string", expression[position:end]))
            position = end
            continue
        match = _TOKEN.match(expression, position)
        if match is None:  # cannot happen: the last alternative takes any character
            raise HclError("an expression could not be read")
        kind = match.lastgroup or "other"
        if kind != "space":
            found.append((kind, match.group(0)))
        position = match.end()
    return found


def normalise(expression: str) -> str:
    """One spelling for an expression: layout outside strings and heredocs does not count.

    ``var.n+1`` and ``var.n + 1``, ``{a: 1}`` and ``{ a = 1 }``, an object on one line and the
    same object over several are each written the same way. Nothing inside a string is touched.
    """
    if "<<" in expression and _HEREDOC.search(expression + "\n"):
        return expression.strip()
    tokens = _tokens(expression)
    out: list[tuple[str, str]] = []  # (kind, text), with "unary" for an operator that belongs to what follows
    brackets: list[list[object]] = []  # [the bracket, whether it is a for expression, open "?" count]

    def ends_value() -> bool:
        return bool(out) and (out[-1][0] in ("word", "string") or out[-1][1] in _VALUE_END)

    for index, (kind, text) in enumerate(tokens):
        if kind == "newline":
            # inside an object a new line ends an entry, exactly as a comma does: write it as one
            upcoming = next(((k, t) for k, t in tokens[index + 1 : index + 40] if k != "newline"), None)
            starts = upcoming is not None and (upcoming[0] in ("word", "string") or upcoming[1] == "(")
            if brackets and brackets[-1][0] == "{" and not brackets[-1][1] and ends_value() and starts:
                out.append(("bracket", ","))
            continue
        if kind == "bracket" and text in "([{":
            opening = next((t for k, t in tokens[index + 1 : index + 40] if k != "newline"), "")
            brackets.append([text, opening == "for", 0])
            out.append((kind, text))
        elif kind == "bracket" and text in ")]}":
            if brackets:
                brackets.pop()
            if out and out[-1][1] == "," and out[-1][0] == "bracket":
                out.pop()  # a trailing comma says nothing
            out.append((kind, text))
        elif kind == "bracket":  # a comma
            if out and not (out[-1][0] == "bracket" and out[-1][1] in ",([{"):
                out.append((kind, text))
        elif kind == "operator":
            if text in _UNARY and not ends_value():
                out.append(("unary", text))
            elif text == "*" and not ends_value():
                out.append(("word", text))  # a splat: [*] and .*
            elif text == "?":
                if brackets:
                    brackets[-1][2] = int(brackets[-1][2]) + 1  # type: ignore[call-overload]
                out.append((kind, text))
            elif text == ":" and brackets and brackets[-1][0] == "{" and not brackets[-1][1] and not brackets[-1][2]:
                out.append((kind, "="))  # { a: 1 } is { a = 1 }
            elif text == ":" and brackets and brackets[-1][2]:
                brackets[-1][2] = int(brackets[-1][2]) - 1  # type: ignore[call-overload]
                out.append((kind, text))
            else:
                out.append((kind, text))
        else:
            out.append((kind, text))

    pieces: list[str] = []
    previous: tuple[str, str] | None = None
    for kind, text in out:
        if previous is not None and _spaced(previous, (kind, text)):
            pieces.append(" ")
        pieces.append(text)
        previous = (kind, text)
    return "".join(pieces)


def _spaced(left: tuple[str, str], right: tuple[str, str]) -> bool:
    """Whether a space goes between two neighbouring pieces of an expression."""
    (left_kind, left_text), (right_kind, right_text) = left, right
    if left_kind == "unary" or (left_kind == "bracket" and left_text in "([{"):
        return False
    if right_kind == "bracket" and right_text in ")]},":
        return False
    if (left_kind, left_text) == ("operator", ".") or (right_kind, right_text) == ("operator", "."):
        return False
    if right_kind == "operator" and right_text == "...":
        return False
    if right_kind == "bracket" and right_text in "([":
        # a call or an index sits against what it applies to; after a keyword it does not
        return not (
            (left_kind == "word" and left_text not in ("in", "if", "for"))
            or (left_kind == "bracket" and left_text in ")]}")
            or left_kind == "string"
        )
    return True


def explode(expression: str) -> dict[str, str] | None:
    """The entries of an object written out (``{ a = 1, b = 2 }``), or ``None`` when it is not one.

    Lets a change to one tag show as ``tags.Environment`` instead of as the whole map.
    """
    text = expression.strip()
    if not (text.startswith("{") and text.endswith("}")) or re.match(r"\{\s*for\b", text):
        return None
    try:
        block = parse(text[1:-1])
    except HclError:
        return None
    return None if block.blocks else block.attributes
