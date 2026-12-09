"""The tree of a checked mapping, and the values its leaves give for a record."""

from __future__ import annotations

import calendar
import json
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import date, datetime
from enum import StrEnum
from typing import Final, TypeAlias

from ._errors import ActionError
from ._json import JsonValue

#: A value a mapping writes as it is: text, a number or a boolean.
Constant: TypeAlias = str | int | float | bool
#: A date as `add_months` reads it: `YYYY-MM-DD`, ASCII digits.
_DATE: Final = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
#: The escaped braces of a template, and the brace each writes.
_BRACES: Final = {"{{": "{", "}}": "}"}
#: A part of a checked template: `{{`, `}}`, `{name}`, or text without braces.
_TOKEN: Final = re.compile(r"\{\{|\}\}|\{([^{}]+)\}|[^{}]+")


@dataclass(frozen=True)
class Part:
    """A part of a template: text as it is, or the column whose value it writes."""

    text: str = ""
    column: str | None = None


def parts(template: str) -> tuple[Part, ...]:
    """The parts of a checked template."""
    found: list[Part] = []
    for match in _TOKEN.finditer(template):
        token, column = match.group(0), match.group(1)
        if column is not None:
            found.append(Part(column=column))
        else:
            found.append(Part(text=_BRACES.get(token, token)))
    return tuple(found)


def _fill(template: tuple[Part, ...], record: Mapping[str, JsonValue]) -> str | None:
    """A template filled from `record`; `None` when a column it names is null."""
    texts: list[str] = []
    for part in template:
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
    return "".join(
        part.text if part.column is None else as_text(run.variable(part.column))
        for part in parts(template)
    )


def as_text(value: JsonValue) -> str:
    """A value as a template or a table reads it: JSON's text, a whole number
    without a fraction (as every language reads JSON), text as it is."""
    if isinstance(value, str):
        return value
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return json.dumps(value, separators=(",", ":"), ensure_ascii=False)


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
class Rule:
    """How a checked leaf computes its value."""

    column: str | None = None
    constant: Constant | None = None
    var: str | None = None
    add_months: int | None = None
    default: Constant | None = None
    #: Left out of the hash, as a dict has none; equality still compares it.
    table: Mapping[str, Constant] | None = field(default=None, hash=False)
    unmatched: Constant | None = None
    #: A template, cut into text and `{column}` parts.
    template: tuple[Part, ...] | None = None


def _given(value: Constant | None) -> tuple[Constant, ...]:
    return () if value is None else (value,)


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
    _rule: Rule = field(default=Rule(), repr=False)

    @property
    def constants(self) -> tuple[Constant, ...]:
        """The values it writes that the mapping holds, whatever the record:
        those of its `table` and `unmatched`, or else its constant; then its
        `default`."""
        rule = self._rule
        if rule.table is not None:
            found = (*rule.table.values(), *_given(rule.unmatched))
        else:
            found = _given(rule.constant if rule.add_months is None else None)
        return (*found, *_given(rule.default))

    @property
    def reads_record(self) -> bool:
        """Whether it may write a value outside `constants`: one of a column,
        a template or a variable, or a constant moved by `add_months`."""
        rule = self._rule
        return rule.table is None and (rule.constant is None or rule.add_months is not None)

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


#: A rule of the action that refuses the element of a record: given its repeated
#: node and the values of its leaves and of the leaves of its nodes that are not
#: repeated, why, or `None`.
Refuses: TypeAlias = Callable[[MappingNode, tuple[tuple[MappingLeaf, JsonValue], ...]], str | None]
