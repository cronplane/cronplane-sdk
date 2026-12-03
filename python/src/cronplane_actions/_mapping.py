"""The mapping of records to a document: one tree, the tree of the document,
whose nodes name the streams and columns its values come from. The same
format in every library for actions; it knows nothing of the target format."""

from __future__ import annotations

import calendar
import json
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import date, datetime
from enum import StrEnum
from typing import TYPE_CHECKING, Final, TypeAlias, TypeGuard, cast
from zoneinfo import ZoneInfo

from ._errors import ActionError
from ._json import JsonValue

if TYPE_CHECKING:
    from pathlib import Path

    from ._resolution import Resolution

#: The deepest document accepted: its root is at depth 1.
MAX_DEPTH: Final = 32
#: The most nodes and leaves a document has.
MAX_NODES: Final = 5000
#: The most entries a `table` has: a longer one belongs to the database.
MAX_TABLE: Final = 1000
#: The longest template, value or name, in UTF-8 bytes.
MAX_TEXT_BYTES: Final = 4096
#: The keys of a leaf whose text `MAX_TEXT_BYTES` bounds.
_TEXTS: Final = frozenset({"template", "value"})
#: A value a mapping writes as it is: text, a number or a boolean.
Constant: TypeAlias = str | int | float | bool
#: The keys of a mapping, beside its document.
_TOP: Final = frozenset({"version", "files", "document"})
#: Keys kept for a later version of the format, refused until then.
_LATER: Final = frozenset({"namespaces"})
#: The keys of `files.split_by`.
_SPLIT_BY: Final = frozenset({"from", "column"})
#: The keys of a node that is not a leaf.
_CONTROLS: Final = frozenset({"from", "key", "parent", "only_referenced"})
#: The keys that give a leaf its value.
_SOURCES: Final = frozenset({"column", "template", "value", "var"})
#: The keys that change the value of a leaf.
_MODIFIERS: Final = frozenset({"table", "default", "unmatched", "references", "add_months"})


def _rule_of(leaf: dict[str, JsonValue]) -> _Rule:
    """The rule of a checked leaf."""
    constant = leaf.get("value")
    template = leaf.get("template")
    return _Rule(
        template=_parts(template) if isinstance(template, str) else None,
        column=_text(leaf.get("column")),
        var=_text(leaf.get("var")),
        default=default if _is_constant(default := leaf.get("default")) else None,
        table=cast("dict[str, Constant]", table) if _is_table(table := leaf.get("table")) else None,
        unmatched=other if _is_constant(other := leaf.get("unmatched")) else None,
        add_months=int(months) if _is_whole_number(months := leaf.get("add_months")) else None,
        constant=constant if _is_constant(constant) else None,
    )


@dataclass(frozen=True)
class _Part:
    """A part of a template: text as it is, or the column whose value it writes."""

    text: str = ""
    column: str | None = None


def _parts(template: str) -> tuple[_Part, ...]:
    """The parts of a checked template."""
    parts: list[_Part] = []
    for match in _TOKEN.finditer(template):
        token, column = match.group(0), match.group(1)
        if column is not None:
            parts.append(_Part(column=column))
        else:
            parts.append(_Part(text=_BRACES.get(token, token)))
    return tuple(parts)


def _fill(parts: tuple[_Part, ...], record: Mapping[str, JsonValue]) -> str | None:
    """A template filled from `record`; `None` when a column it names is null."""
    texts: list[str] = []
    for part in parts:
        if part.column is None:
            texts.append(part.text)
            continue
        value = record.get(part.column)
        if value is None:
            return None
        texts.append(as_text(value))
    return "".join(texts)


def _add_months(value: JsonValue, months: int) -> str | None:
    """The date `value` (`YYYY-MM-DD`) moved by `months`, kept within its month:
    the 31st becomes the last day of a shorter month; `None` when it is no date."""
    if not isinstance(value, str) or not _DATE.fullmatch(value):
        return None
    try:
        day = date.fromisoformat(value)
    except ValueError:
        return None
    index = day.year * 12 + day.month - 1 + months
    year, month = divmod(index, 12)
    if not 1 <= year <= date.max.year:
        return None
    _, last = calendar.monthrange(year, month + 1)
    return date(year, month + 1, min(day.day, last)).isoformat()


def fill_variables(template: str, run: MappingRun) -> str:
    """A checked template of variables (a file name) filled from `run`."""
    parts = _parts(template)
    return "".join(
        part.text if part.column is None else as_text(run.variable(part.column)) for part in parts
    )


def as_text(value: JsonValue) -> str:
    """A value as a template or a table reads it: JSON's text, a whole number
    without a fraction (as every language reads JSON), text as it is."""
    if isinstance(value, str):
        return value
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return json.dumps(value, separators=(",", ":"), ensure_ascii=False)


def _text(value: JsonValue) -> str | None:
    return value if isinstance(value, str) else None


def _columns(value: JsonValue) -> tuple[str, ...] | None:
    """The columns of a checked `key` or `parent`: one name, or a list of names."""
    if isinstance(value, str):
        return (value,)
    if isinstance(value, list):
        return tuple(str(column) for column in value)
    return None


def _is_too_long(text: str) -> bool:
    return len(text.encode()) > MAX_TEXT_BYTES


def _is_text(value: JsonValue) -> bool:
    return isinstance(value, str)


def _is_constant(value: JsonValue) -> TypeGuard[Constant]:
    return isinstance(value, str | int | float | bool)


def _is_whole_number(value: JsonValue) -> TypeGuard[int | float]:
    """An integer, as JSON reads one: `6` and `6.0`, never `true`."""
    if isinstance(value, bool):
        return False
    return isinstance(value, int) or (isinstance(value, float) and value.is_integer())


def _is_table(value: JsonValue) -> bool:
    return isinstance(value, dict) and bool(value) and all(map(_is_constant, value.values()))


#: The form of the value of each key of a leaf; `table` has its own code.
_LEAF_FORMS: Final[Mapping[str, Callable[[JsonValue], bool]]] = {
    "column": _is_text,
    "template": _is_text,
    "var": _is_text,
    "references": _is_text,
    "value": _is_constant,
    "default": _is_constant,
    "unmatched": _is_constant,
    "add_months": _is_whole_number,
}
#: The words of the format, refused as names of children: `=` escapes them.
RESERVED_WORDS: Final = _CONTROLS | _SOURCES | _MODIFIERS
#: The words whose value is an object of their own: an object of objects is a child.
_OBJECTS: Final = frozenset({"parent", "table"})
#: The variables of the time the run started, in the time zone the step gives.
_RUN_TIMES: Final = frozenset({"run_date", "run_started_at"})
#: A file name or a template: text, `{name}`, and `{{` or `}}` for a brace.
_TEMPLATE: Final = re.compile(r"(?:[^{}]|\{\{|\}\}|\{[^{}]+\})*")
#: A date as `add_months` reads it: `YYYY-MM-DD`, ASCII digits.
_DATE: Final = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
#: The escaped braces of a template, and the brace each writes.
_BRACES: Final = {"{{": "{", "}}": "}"}
#: A part of a checked template: `{{`, `}}`, `{name}`, or text without braces.
_TOKEN: Final = re.compile(r"\{\{|\}\}|\{([^{}]+)\}|[^{}]+")
#: One `{name}` of a template, or an escaped brace (no name).
_PLACEHOLDER: Final = re.compile(r"\{\{|\}\}|\{([^{}]+)\}")


class MappingCode(StrEnum):
    """What a mapping breaks, the same in every library."""

    VERSION = "version"
    MISSING_KEY = "missing_key"
    EMPTY_NODE = "empty_node"
    UNKNOWN_KEY = "unknown_key"
    RESERVED = "reserved"
    UNKNOWN_VAR = "unknown_var"
    TIMEZONE = "timezone"
    UNKNOWN_STREAM = "unknown_stream"
    UNKNOWN_COLUMN = "unknown_column"
    KEY = "key"
    PARENT = "parent"
    ONLY_REFERENCED = "only_referenced"
    SOURCE = "source"
    REFERENCES = "references"
    AMBIGUOUS_NAME = "ambiguous_name"
    NO_ROW = "no_row"
    TEMPLATE = "template"
    TABLE = "table"
    SPLIT_UNLINKED = "split_unlinked"
    TOO_LARGE = "too_large"


@dataclass(frozen=True)
class MappingProblem:
    """A flaw of a mapping: its place (`document.a.@b`, `""` for the mapping
    itself) and what it breaks."""

    at: str
    code: MappingCode


class DocumentMappingError(ActionError):
    """The mapping cannot be used: it lists every problem found."""

    def __init__(self, problems: tuple[MappingProblem, ...]) -> None:
        super().__init__("; ".join(f"{p.at or '/'}: {p.code}" for p in problems))
        self.problems = problems


@dataclass(frozen=True)
class Kept:
    """The value a leaf writes for a record; `None` for a null value, which the
    action leaves out or rejects when its target needs one."""

    value: JsonValue


@dataclass(frozen=True)
class Rejected:
    """A record a leaf cannot write, and why: a line of the rejected file."""

    reason: str


#: What a leaf gives for a record.
LeafValue: TypeAlias = Kept | Rejected


@dataclass(frozen=True)
class MappingRun:
    """What the values of one file of a run depend on, beside its records."""

    #: When the run started, in the time zone of the mapping: `run_date` and
    #: `run_started_at`; `None` when the mapping has no time zone.
    started_at: datetime | None
    #: The value of `files.split_by` this file holds; `None` without one.
    split: str | None
    #: The variables the flow gives, by name.
    variables: Mapping[str, Constant]

    def variable(self, name: str) -> JsonValue:
        """The value of the variable `name`: `split`, `run_date`,
        `run_started_at`, or a variable of the flow."""
        started = self.started_at
        if name == "split":
            return self.split
        if name == "run_date":
            return started.date().isoformat() if started else None
        if name == "run_started_at":
            return started.isoformat(timespec="seconds") if started else None
        return self.variables.get(name)


@dataclass(frozen=True)
class _Rule:
    """How a checked leaf computes its value."""

    column: str | None = None
    constant: Constant | None = None
    var: str | None = None
    add_months: int | None = None
    default: Constant | None = None
    table: Mapping[str, Constant] | None = None
    unmatched: Constant | None = None
    #: A template, cut into text and `{column}` parts.
    template: tuple[_Part, ...] | None = None


@dataclass(frozen=True)
class MappingLeaf:
    """A leaf of a checked mapping: one value of the document."""

    #: Its name in the document, without the `@` of an attribute or the `=`
    #: that escapes a reserved word.
    name: str
    #: Whether the mapping writes it `@name`: an attribute in XML.
    is_attribute: bool
    #: The names from the root down to it, `/` between them, `@` before an
    #: attribute: `orders/order/@id`.
    path: str
    #: The path of the repeated node its value is a key of (`references`).
    references: str | None = None
    _rule: _Rule = field(default=_Rule(), repr=False)

    def value(self, record: Mapping[str, JsonValue], run: MappingRun) -> LeafValue:
        """The value of this leaf for `record`, a record of the nearest repeated
        node above; `references` is checked against the other records later."""
        value = self._source(record, run)
        if self._rule.add_months is not None and value is not None:
            moved = _add_months(value, self._rule.add_months)
            if moved is None:
                return Rejected(f"{as_text(value)!r} is not a date YYYY-MM-DD")
            value = moved
        if value is None:
            return Kept(self._rule.default)
        return self._looked_up(value)

    def _looked_up(self, value: JsonValue) -> LeafValue:
        """`value` through the `table` of this leaf, if it has one."""
        table = self._rule.table
        if table is None:
            return Kept(value)
        text = as_text(value)
        if text in table:
            return Kept(table.get(text))
        if self._rule.unmatched is not None:
            return Kept(self._rule.unmatched)
        return Rejected(f"{text!r} is not in the table")

    def _source(self, record: Mapping[str, JsonValue], run: MappingRun) -> JsonValue:
        """The value of the source of this leaf, before its modifiers."""
        rule = self._rule
        if rule.column is not None:
            return record.get(rule.column)
        if rule.template is not None:
            return _fill(rule.template, record)
        if rule.var is not None:
            return run.variable(rule.var)
        return rule.constant


@dataclass(frozen=True)
class MappingNode:
    """A node of a checked mapping."""

    #: Its name in the document, without the `=` that escapes a reserved word.
    name: str
    #: The names from the root down to it, `/` between them; `""` for the document.
    path: str
    #: Its nodes and leaves, in the order of the mapping.
    children: tuple[MappingNode | MappingLeaf, ...]
    #: The stream of a repeated node: one node per record; `None` otherwise.
    stream: str | None = None
    #: The columns that identify a record of its stream.
    key: tuple[str, ...] | None = None
    #: The columns that hold the key of the repeated node above.
    parent: tuple[str, ...] | None = None
    #: Whether it keeps only the records a kept leaf references.
    only_referenced: bool = False


@dataclass(frozen=True)
class DocumentMapping:
    """A mapping, read once and checked against the streams it reads."""

    #: The variables the flow gives, by name.
    variables: Mapping[str, Constant]
    #: The time zone of `run_date` and `run_started_at`.
    timezone: ZoneInfo | None
    #: The document: a node without a name, whose children are the keys of
    #: `document` (XML wants one, its root).
    document: MappingNode
    #: `files.split_by`: the stream split and its column; `None` without one.
    split_by: tuple[str, str] | None = None
    #: `files.name`, a template of the variables; `None` without one.
    file_name: str | None = None

    def resolve(
        self,
        *,
        workdir: Path,
        started_at: datetime,
        required: Callable[[MappingLeaf], bool],
    ) -> Resolution:
        """Level 3: the records of the run, kept in a database in `workdir`
        while the resolution is open, resolved into files and rejections.
        `required` says whether the target needs a value for a leaf."""
        from ._resolution import Resolution  # noqa: PLC0415 - sqlite3 only when used

        return Resolution(self, workdir, started_at, required)

    def run(self, *, started_at: datetime, split: str | None) -> MappingRun:
        """The run of one file: when the run started, and its split value."""
        if started_at.tzinfo is None:
            # A naive time would be read in the time zone of the worker.
            raise ValueError("started_at needs a time zone")
        local = started_at.astimezone(self.timezone) if self.timezone is not None else None
        return MappingRun(local, split, self.variables)

    @classmethod
    def parse(
        cls,
        value: JsonValue,
        *,
        columns: Mapping[str, frozenset[str]],
        variables: Mapping[str, Constant],
        timezone: ZoneInfo | None,
    ) -> DocumentMapping:
        """Reads `value`, a mapping already decoded, against the columns of each
        stream the step consumes and the variables the flow gives."""
        names = frozenset(variables)
        if not isinstance(value, dict):
            raise DocumentMappingError((MappingProblem("", MappingCode.VERSION),))
        files = value.get("files")
        split_by = files.get("split_by") if isinstance(files, dict) else None
        split = split_by.get("from") if isinstance(split_by, dict) else None
        split_column = split_by.get("column") if isinstance(split_by, dict) else None
        check = _Check(
            columns,
            names if split_by is None else names | {"split"},
            timezone,
            split if isinstance(split, str) else None,
        )
        for key, item in value.items():
            if key in _LATER:
                check.add(key, MappingCode.RESERVED)
            elif key not in _TOP:
                check.add(key, MappingCode.UNKNOWN_KEY)
            elif key == "version" and (isinstance(item, bool) or item != 1):
                check.add(key, MappingCode.VERSION)
            elif key == "files":
                check.files(item)
        if "version" not in value:
            check.add("version", MappingCode.VERSION)
        document = value.get("document")
        check.document(document)
        if check.found:
            raise DocumentMappingError(tuple(check.found))
        return cls(
            variables=dict(variables),
            timezone=timezone,
            document=check.build("", (), cast("dict[str, JsonValue]", document)),
            split_by=(split, str(split_column)) if isinstance(split, str) else None,
            file_name=_text(files.get("name")) if isinstance(files, dict) else None,
        )


@dataclass(frozen=True)
class _Repeated:
    """The nearest repeated node above a node: the one its `parent` names."""

    #: Its place in the mapping.
    at: str
    #: The names of the nodes from the root down to it: its path is `a/b/c`.
    trail: tuple[str, ...]
    #: Its `key`, as the mapping writes it; `None` when it has none.
    key: JsonValue
    #: The columns of its stream; `None` when the step does not consume it.
    columns: frozenset[str] | None

    @property
    def name(self) -> str:
        return self.path.rpartition("/")[2]

    @property
    def path(self) -> str:
        return "/".join(self.trail)


def _names(template: str) -> list[str]:
    """The names a template writes as `{name}`."""
    return [name for name in _PLACEHOLDER.findall(template) if name]


def _is_child(word: str, value: JsonValue) -> bool:
    """Whether `value`, written under a reserved word, has the form of a child:
    the word was meant as a name, and `=` escapes it."""
    if not isinstance(value, dict):
        return False
    return word not in _OBJECTS or any(isinstance(v, dict) for v in value.values())


@dataclass
class _Check:
    """What a mapping is checked against, and the problems found so far."""

    columns: Mapping[str, frozenset[str]]
    variables: frozenset[str]
    timezone: ZoneInfo | None
    #: The stream `files.split_by` splits; `None` without one.
    split: str | None
    found: list[MappingProblem] = field(default_factory=list[MappingProblem])
    #: The nodes and leaves met so far.
    nodes: int = 0
    #: The places of the nodes with `only_referenced` met so far.
    only_referenced: list[str] = field(default_factory=list[str])
    #: The leaves with `references` met so far: their place and the node they name.
    references: list[tuple[str, str]] = field(default_factory=list[tuple[str, str]])
    #: The `parent` that name a node by its name: their place and that name.
    parent_names: list[tuple[str, str]] = field(default_factory=list[tuple[str, str]])
    #: The repeated nodes met so far.
    repeated: list[_Repeated] = field(default_factory=list["_Repeated"])

    def add(self, at: str, code: MappingCode) -> None:
        problem = MappingProblem(at, code)
        if problem not in self.found:
            self.found.append(problem)

    def document(self, document: JsonValue) -> None:
        if document is None:
            self.add("document", MappingCode.MISSING_KEY)
        elif not isinstance(document, dict):
            self.add("document", MappingCode.RESERVED)
        elif not document:
            self.add("document", MappingCode.EMPTY_NODE)
        else:
            for name, node in document.items():
                self.node(f"document.{name}", node, (name.removeprefix("="),))
            self.referenced()

    def node(
        self, at: str, node: JsonValue, trail: tuple[str, ...], above: _Repeated | None = None
    ) -> None:
        self.nodes += 1
        if self.nodes > MAX_NODES:
            self.add("document", MappingCode.TOO_LARGE)
        elif len(trail) > MAX_DEPTH:
            self.add(at, MappingCode.TOO_LARGE)
        elif not isinstance(node, dict):
            self.add(at, MappingCode.SOURCE)
        elif self.is_leaf(node):
            self.leaf(at, node, above)
        elif not node:
            self.add(at, MappingCode.EMPTY_NODE)
        else:
            self.branch(at, node, trail, above)

    def branch(
        self,
        at: str,
        node: dict[str, JsonValue],
        trail: tuple[str, ...],
        above: _Repeated | None,
    ) -> None:
        """A node with children: repeated when it has `from`."""
        repeated = "from" in node
        if above is not None and repeated and "parent" not in node:
            self.add(at, MappingCode.PARENT)
        if (
            above is None
            and repeated
            and self.split is not None
            and node.get("from") != self.split
            and node.get("only_referenced") is not True
        ):
            self.add(at, MappingCode.SPLIT_UNLINKED)
        stream = node.get("from")
        names = self.columns.get(stream) if isinstance(stream, str) else None
        here = _Repeated(at, trail, node.get("key"), names) if repeated else above
        if here is not None and here is not above:
            self.repeated.append(here)
        for name, child in node.items():
            if _is_too_long(name):
                self.add(f"{at}.{name}", MappingCode.TOO_LARGE)
            elif name in RESERVED_WORDS and (name not in _CONTROLS or _is_child(name, child)):
                self.add(f"{at}.{name}", MappingCode.RESERVED)
            elif name == "from":
                self.stream(f"{at}.from", child)
            elif name == "key":
                self.key(f"{at}.key", child, names, repeated=repeated)
            elif name == "only_referenced":
                self.wants_references(at, child, has_key="key" in node)
            elif name == "parent":
                self.parent(f"{at}.parent", child, above, names)
            elif name.startswith("@") and not self.is_leaf(child):
                self.add(f"{at}.{name}", MappingCode.SOURCE)
            else:
                self.node(f"{at}.{name}", child, (*trail, name.removeprefix("=")), here)

    def wants_references(self, at: str, only_referenced: JsonValue, *, has_key: bool) -> None:
        if not isinstance(only_referenced, bool):
            self.add(f"{at}.only_referenced", MappingCode.RESERVED)
        elif only_referenced:
            self.only_referenced.append(at)
            if not has_key:
                self.add(at, MappingCode.KEY)

    @staticmethod
    def is_leaf(node: JsonValue) -> bool:
        return isinstance(node, dict) and any(
            w in node and not _is_child(w, node.get(w)) for w in _SOURCES
        )

    def leaf(self, at: str, leaf: dict[str, JsonValue], row: _Repeated | None) -> None:
        """A leaf; `row` is the repeated node whose record it reads."""
        if len(_SOURCES & leaf.keys()) > 1:
            self.add(at, MappingCode.SOURCE)
        for key, item in leaf.items():
            self.leaf_key(f"{at}.{key}", key, item)
        self.source(at, leaf, row)
        table = leaf.get("table")
        if "table" in leaf and not _is_table(table):
            self.add(f"{at}.table", MappingCode.TABLE)
        elif isinstance(table, dict) and len(table) > MAX_TABLE:
            self.add(f"{at}.table", MappingCode.TOO_LARGE)
        if "unmatched" in leaf and "table" not in leaf:
            self.add(f"{at}.unmatched", MappingCode.TABLE)
        target = leaf.get("references")
        if isinstance(target, str):
            self.references.append((at, target))

    def leaf_key(self, at: str, key: str, item: JsonValue) -> None:
        """The form of one key of a leaf."""
        form = _LEAF_FORMS.get(key)
        if key not in _SOURCES | _MODIFIERS:
            self.add(at, MappingCode.UNKNOWN_KEY)
        elif form is not None and not form(item):
            self.add(at, MappingCode.RESERVED)
        elif key in _TEXTS and isinstance(item, str) and _is_too_long(item):
            self.add(at, MappingCode.TOO_LARGE)

    def source(self, at: str, leaf: dict[str, JsonValue], row: _Repeated | None) -> None:
        """What the source of a leaf names: a column of its record, or a variable."""
        columns = row.columns if row is not None else None
        column = leaf.get("column")
        template = leaf.get("template")
        var = leaf.get("var")
        if row is None and ("column" in leaf or "template" in leaf):
            self.add(at, MappingCode.NO_ROW)
        elif isinstance(column, str) and columns is not None and column not in columns:
            self.add(at, MappingCode.UNKNOWN_COLUMN)
        if isinstance(template, str) and (
            not _TEMPLATE.fullmatch(template)
            or (columns is not None and any(c not in columns for c in _names(template)))
        ):
            self.add(at, MappingCode.TEMPLATE)
        if isinstance(var, str):
            self.variable(at, var)

    def referenced(self) -> None:
        named: set[str] = set()
        for at, target in self.references:
            found = self.resolve(target)
            if not found:
                self.add(at, MappingCode.REFERENCES)
            elif len(found) > 1:
                self.add(at, MappingCode.AMBIGUOUS_NAME)
            else:
                self.check_target(at, found)
                named.update(node.at for node in found)
        for at, target in self.parent_names:
            if len(self.resolve(target)) > 1:
                self.add(at, MappingCode.AMBIGUOUS_NAME)
        for at in self.only_referenced:
            if at not in named:
                self.add(f"{at}.only_referenced", MappingCode.ONLY_REFERENCED)

    def check_target(self, at: str, found: list[_Repeated]) -> None:
        for node in found:
            if node.key is None:
                self.add(node.at, MappingCode.KEY)
            elif isinstance(node.key, list) and len(node.key) != 1:
                self.add(at, MappingCode.REFERENCES)

    def build(self, key: str, trail: tuple[str, ...], node: dict[str, JsonValue]) -> MappingNode:
        """The node of a mapping this check found no problem in."""
        children: list[MappingNode | MappingLeaf] = []
        for name, child in node.items():
            if name in _CONTROLS or not isinstance(child, dict):
                continue
            plain = name.removeprefix("@").removeprefix("=")
            if self.is_leaf(child):
                children.append(
                    MappingLeaf(
                        plain,
                        name.startswith("@"),
                        "/".join((*trail, name.removeprefix("="))),
                        self.target(child),
                        _rule_of(child),
                    )
                )
            else:
                children.append(self.build(name, (*trail, plain), child))
        parent = node.get("parent")
        return MappingNode(
            key.removeprefix("="),
            "/".join(trail),
            tuple(children),
            _text(node.get("from")),
            _columns(node.get("key")),
            _columns(next(iter(parent.values()), None) if isinstance(parent, dict) else None),
            node.get("only_referenced") is True,
        )

    def target(self, leaf: dict[str, JsonValue]) -> str | None:
        """The path of the repeated node a checked leaf references."""
        name = leaf.get("references")
        found = self.resolve(name) if isinstance(name, str) else []
        return next((node.path for node in found), None)

    def resolve(self, target: str) -> list[_Repeated]:
        """The repeated nodes `target` names: by its path when it has a `/`,
        else by its name."""
        if "/" in target:
            return [node for node in self.repeated if node.path == target]
        return [node for node in self.repeated if node.name == target]

    def parent(
        self, at: str, parent: JsonValue, above: _Repeated | None, names: frozenset[str] | None
    ) -> None:
        if not isinstance(parent, dict) or len(parent) != 1 or above is None:
            self.add(at, MappingCode.PARENT)
            return
        [(target, joined)] = parent.items()
        if target not in (above.name, above.path):
            self.add(at, MappingCode.PARENT)
            return
        if target == above.name:
            self.parent_names.append((at, target))
        if above.key is None:
            self.add(above.at, MappingCode.KEY)
            return
        count = len(joined) if isinstance(joined, list) else 1
        if isinstance(above.key, list) and count != len(above.key):
            self.add(at, MappingCode.PARENT)
        elif names is not None and any(
            not isinstance(c, str) or c not in names
            for c in (joined if isinstance(joined, list) else [joined])
        ):
            self.add(at, MappingCode.UNKNOWN_COLUMN)

    def key(self, at: str, key: JsonValue, names: frozenset[str] | None, *, repeated: bool) -> None:
        if (
            not repeated
            or not isinstance(key, list)
            or not key
            or len(set(map(str, key))) != len(key)
            or (names is not None and any(not isinstance(c, str) or c not in names for c in key))
        ):
            self.add(at, MappingCode.KEY)

    def stream(self, at: str, stream: JsonValue) -> None:
        if not isinstance(stream, str):
            self.add(at, MappingCode.RESERVED)
        elif stream not in self.columns:
            self.add(at, MappingCode.UNKNOWN_STREAM)

    def files(self, files: JsonValue) -> None:
        if not isinstance(files, dict):
            self.add("files", MappingCode.RESERVED)
            return
        for key, item in files.items():
            if key == "split_by":
                self.split_by(item)
            elif key == "name":
                self.file_name(item)
            else:
                self.add(f"files.{key}", MappingCode.UNKNOWN_KEY)

    def split_by(self, split_by: JsonValue) -> None:
        if not isinstance(split_by, dict):
            self.add("files.split_by", MappingCode.RESERVED)
            return
        for key in split_by:
            if key not in _SPLIT_BY:
                self.add(f"files.split_by.{key}", MappingCode.UNKNOWN_KEY)
        stream = split_by.get("from")
        names = self.columns.get(stream) if isinstance(stream, str) else None
        if stream is None:
            self.add("files.split_by.from", MappingCode.MISSING_KEY)
        elif names is None:
            self.add("files.split_by.from", MappingCode.UNKNOWN_STREAM)
        column = split_by.get("column")
        if column is None:
            self.add("files.split_by.column", MappingCode.MISSING_KEY)
        elif names is not None and (not isinstance(column, str) or column not in names):
            self.add("files.split_by.column", MappingCode.UNKNOWN_COLUMN)

    def file_name(self, name: JsonValue) -> None:
        if not isinstance(name, str):
            self.add("files.name", MappingCode.RESERVED)
            return
        if not _TEMPLATE.fullmatch(name):
            self.add("files.name", MappingCode.TEMPLATE)
        for variable in _names(name):
            self.variable("files.name", variable)

    def variable(self, at: str, name: str) -> None:
        if name in _RUN_TIMES:
            if self.timezone is None:
                self.add(at, MappingCode.TIMEZONE)
        elif name not in self.variables:
            self.add(at, MappingCode.UNKNOWN_VAR)
