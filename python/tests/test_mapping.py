"""The mapping of records to a document: the cases every library for actions
passes (`contract/mapping/cases.json`), and what this library adds to them."""

from __future__ import annotations

import json
from pathlib import Path
from typing import cast
from zoneinfo import ZoneInfo

import pytest

from cronplane_actions import DocumentMapping, DocumentMappingError
from cronplane_actions._json import JsonValue
from cronplane_actions._mapping import (
    MAX_DEPTH,
    MAX_NODES,
    MAX_TABLE,
    MAX_TEXT_BYTES,
    RESERVED_WORDS,
)

_CASES = cast(
    "dict[str, JsonValue]",
    json.loads(
        (Path(__file__).parents[2] / "contract/mapping/cases.json").read_text(encoding="utf-8")
    ),
)
_ACCEPTED = cast("list[dict[str, JsonValue]]", _CASES["accepted"])
_REFUSED = cast("list[dict[str, JsonValue]]", _CASES["refused"])
_RESERVED = cast("list[str]", _CASES["reserved"])
_LIMITS = cast("dict[str, int]", _CASES["limits"])


def _problems(document: JsonValue) -> list[tuple[str, str]]:
    """The problems of a mapping with `document`, which may read a stream `rows`
    without columns; none when it is accepted."""
    mapping: JsonValue = {"version": 1, "document": document}
    try:
        DocumentMapping.parse(
            mapping, columns={"rows": frozenset()}, variables=frozenset(), timezone=None
        )
    except DocumentMappingError as refused:
        return [(p.at, str(p.code)) for p in refused.problems]
    return []


def _nested(depth: int) -> JsonValue:
    """A node `depth` levels deep, itself included, the last one a leaf."""
    node: JsonValue = {"value": "x"}
    for _ in range(depth - 1):
        node = {"n": node}
    return node


def _parse(case: dict[str, JsonValue]) -> DocumentMapping:
    columns = cast("dict[str, list[str]]", case["columns"])
    timezone = case["timezone"]
    return DocumentMapping.parse(
        case["mapping"],
        columns={stream: frozenset(names) for stream, names in columns.items()},
        variables=frozenset(cast("list[str]", case["variables"])),
        timezone=ZoneInfo(timezone) if isinstance(timezone, str) else None,
    )


@pytest.mark.parametrize("case", _ACCEPTED, ids=lambda c: str(c["name"]))
def test_an_accepted_mapping_gives_its_root(case: dict[str, JsonValue]) -> None:
    assert _parse(case).root == case["root"]


@pytest.mark.parametrize("case", _REFUSED, ids=lambda c: str(c["name"]))
def test_a_refused_mapping_gives_every_problem(case: dict[str, JsonValue]) -> None:
    with pytest.raises(DocumentMappingError) as refused:
        _parse(case)
    found = sorted((p.at, str(p.code)) for p in refused.value.problems)
    problems = cast("list[dict[str, str]]", case["problems"])
    assert found == sorted((p["at"], p["code"]) for p in problems)


def test_the_reserved_words_are_those_of_the_contract() -> None:
    assert sorted(RESERVED_WORDS) == sorted(_RESERVED)


@pytest.mark.parametrize("word", _RESERVED)
def test_a_reserved_word_written_as_a_child_is_refused(word: str) -> None:
    child: JsonValue = {"text": {"value": "x"}}
    mapping: JsonValue = {
        "version": 1,
        "document": {"box": {"item": {"label": {"value": "x"}, word: child}}},
    }
    with pytest.raises(DocumentMappingError) as refused:
        DocumentMapping.parse(mapping, columns={}, variables=frozenset(), timezone=None)
    found = [(p.at, str(p.code)) for p in refused.value.problems]
    assert found == [(f"document.box.item.{word}", "reserved")]


@pytest.mark.parametrize("months", [float("inf"), float("nan")])
def test_add_months_that_yaml_reads_as_infinity_is_refused(months: float) -> None:
    mapping: JsonValue = {
        "version": 1,
        "document": {
            "rows": {"row": {"from": "rows", "@a": {"column": "d", "add_months": months}}}
        },
    }
    with pytest.raises(DocumentMappingError) as refused:
        DocumentMapping.parse(
            mapping, columns={"rows": frozenset({"d"})}, variables=frozenset(), timezone=None
        )
    found = [(p.at, str(p.code)) for p in refused.value.problems]
    assert found == [("document.rows.row.@a.add_months", "reserved")]


def test_a_mapping_as_deep_as_the_limit_is_accepted() -> None:
    assert _LIMITS["depth"] == MAX_DEPTH
    assert _problems({"root": _nested(MAX_DEPTH)}) == []


def test_a_mapping_deeper_than_the_limit_is_refused() -> None:
    at = "document.root" + ".n" * MAX_DEPTH
    assert _problems({"root": _nested(MAX_DEPTH + 1)}) == [(at, "too_large")]


def _wide(nodes: int) -> JsonValue:
    """A document of `nodes` nodes: a root and its leaves."""
    return {"root": {f"a{i}": {"value": "x"} for i in range(nodes - 1)}}


def test_a_mapping_with_as_many_nodes_as_the_limit_is_accepted() -> None:
    assert _LIMITS["nodes"] == MAX_NODES
    assert _problems(_wide(MAX_NODES)) == []


def test_a_mapping_with_more_nodes_than_the_limit_is_refused() -> None:
    assert _problems(_wide(MAX_NODES + 1)) == [("document", "too_large")]


def _coded(entries: int) -> JsonValue:
    """A document whose leaf has a table of `entries` entries."""
    table: JsonValue = {str(i): "x" for i in range(entries)}
    return {"root": {"code": {"value": 1, "table": table}}}


def test_a_table_as_long_as_the_limit_is_accepted() -> None:
    assert _LIMITS["table"] == MAX_TABLE
    assert _problems(_coded(MAX_TABLE)) == []


def test_a_table_longer_than_the_limit_is_refused() -> None:
    assert _problems(_coded(MAX_TABLE + 1)) == [("document.root.code.table", "too_large")]


#: A text of exactly the limit in UTF-8 bytes: `é` takes two.
_LONGEST = "é" * (4096 // 2)


def _texts(text: str) -> dict[str, tuple[JsonValue, str]]:
    """Documents that hold `text` as a template, a value and a name, with the
    place a problem of that text has."""
    return {
        "template": (
            {"root": {"row": {"from": "rows", "a": {"template": text}}}},
            "document.root.row.a.template",
        ),
        "value": ({"root": {"a": {"value": text}}}, "document.root.a.value"),
        "name": ({"root": {text: {"value": "x"}}}, f"document.root.{text}"),
    }


@pytest.mark.parametrize("kind", ["template", "value", "name"])
def test_a_text_as_long_as_the_limit_is_accepted(kind: str) -> None:
    assert _LIMITS["text_bytes"] == MAX_TEXT_BYTES == len(_LONGEST.encode())
    document, _ = _texts(_LONGEST)[kind]
    assert _problems(document) == []


@pytest.mark.parametrize("kind", ["template", "value", "name"])
def test_a_text_longer_than_the_limit_is_refused(kind: str) -> None:
    document, at = _texts(_LONGEST + "a")[kind]
    assert _problems(document) == [(at, "too_large")]


def test_a_mapping_far_deeper_than_the_limit_is_refused_without_recursing_into_it() -> None:
    problems = _problems({"root": _nested(100_000)})
    assert problems == [("document.root" + ".n" * MAX_DEPTH, "too_large")]
