"""The mapping of records to a document: the cases every library for actions
passes (`contract/mapping/cases.json`), and what this library adds to them."""

from __future__ import annotations

import json
import re
from datetime import datetime
from pathlib import Path
from typing import cast
from zoneinfo import ZoneInfo

import pytest

from cronplane_actions import (
    DocumentElement,
    DocumentMapping,
    DocumentMappingError,
    Kept,
    MappingLeaf,
    MappingNode,
    Refuses,
    Rejected,
    ResolutionError,
    as_text,
)
from cronplane_actions._json import JsonValue
from cronplane_actions._mapping_check import (
    MAX_DEPTH,
    MAX_NODES,
    MAX_TABLE,
    MAX_TEXT_BYTES,
    RESERVED_WORDS,
)


def _case_id(case: dict[str, JsonValue]) -> str:
    """The name of a case as a test id: letters, digits and dashes only, so
    that every tool passes it back to pytest as it is."""
    return re.sub(r"[^a-z0-9]+", "-", str(case["name"]).lower()).strip("-")


# Found by walking up: mutmut runs the tests from a copy of the package, `mutants/`.
_CASES = cast(
    "dict[str, JsonValue]",
    json.loads(
        next(
            folder / "contract/mapping/cases.json"
            for folder in Path(__file__).parents
            if (folder / "contract").is_dir()
        ).read_text(encoding="utf-8")
    ),
)
_ACCEPTED = cast("list[dict[str, JsonValue]]", _CASES["accepted"])
_REFUSED = cast("list[dict[str, JsonValue]]", _CASES["refused"])
_RESERVED = cast("list[str]", _CASES["reserved"])
_VALUES = cast("list[dict[str, JsonValue]]", _CASES["values"])
_CONSTANTS = cast("list[dict[str, JsonValue]]", _CASES["constants"])
_TEXTS = cast("list[dict[str, JsonValue]]", _CASES["texts"])
_DOCUMENTS = cast("list[dict[str, JsonValue]]", _CASES["documents"])
_LIMITS = cast("dict[str, int]", _CASES["limits"])


def _problems(document: JsonValue) -> list[tuple[str, str]]:
    """The problems of a mapping with `document`, which may read a stream `rows`
    without columns; none when it is accepted."""
    mapping: JsonValue = {"version": 1, "document": document}
    try:
        DocumentMapping.parse(mapping, columns={"rows": frozenset()}, variables={}, timezone=None)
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
        variables=cast("dict[str, str]", case["variables"]),
        timezone=ZoneInfo(timezone) if isinstance(timezone, str) else None,
    )


@pytest.mark.parametrize("case", _ACCEPTED, ids=_case_id)
def test_an_accepted_mapping_gives_its_root(case: dict[str, JsonValue]) -> None:
    assert [child.name for child in _parse(case).document.children] == [case["root"]]


@pytest.mark.parametrize("case", _REFUSED, ids=_case_id)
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
        DocumentMapping.parse(mapping, columns={}, variables={}, timezone=None)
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
            mapping, columns={"rows": frozenset({"d"})}, variables={}, timezone=None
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


def _checked(document: JsonValue, **columns: list[str]) -> DocumentMapping:
    """The checked mapping of `document`, its streams given by name."""
    return DocumentMapping.parse(
        {"version": 1, "document": document},
        columns={stream: frozenset(names) for stream, names in columns.items()},
        variables={},
        timezone=None,
    )


def test_a_node_keeps_its_children_in_the_order_of_the_mapping() -> None:
    [root] = _checked(
        {"note": {"@lang": {"value": "fr"}, "=key": {"value": "k"}, "body": {"p": {"value": "x"}}}}
    ).document.children
    assert isinstance(root, MappingNode)
    kinds = [
        (child.name, type(child).__name__, isinstance(child, MappingLeaf) and child.is_attribute)
        for child in root.children
    ]
    assert kinds == [
        ("lang", "MappingLeaf", True),
        ("key", "MappingLeaf", False),
        ("body", "MappingNode", False),
    ]
    body = root.children[2]
    assert isinstance(body, MappingNode)
    assert [child.name for child in body.children] == ["p"]


def _child(node: MappingNode | MappingLeaf, name: str) -> MappingNode | MappingLeaf:
    assert isinstance(node, MappingNode)
    [found] = [child for child in node.children if child.name == name]
    return found


def test_a_repeated_node_keeps_its_stream_key_parent_and_references() -> None:
    mapping = _checked(
        {
            "book": {
                "client": {
                    "from": "clients",
                    "key": ["id"],
                    "only_referenced": True,
                    "@id": {"column": "id"},
                    "address": {
                        "from": "addresses",
                        "parent": {"client": "client_id"},
                        "@city": {"column": "city"},
                    },
                },
                "order": {
                    "from": "orders",
                    "@client": {"column": "client_id", "references": "client"},
                },
            }
        },
        clients=["id"],
        addresses=["client_id", "city"],
        orders=["client_id"],
    )
    book = _child(mapping.document, "book")
    assert isinstance(book, MappingNode)
    client = _child(book, "client")
    address = _child(client, "address")
    assert isinstance(client, MappingNode)
    assert isinstance(address, MappingNode)
    assert (client.path, client.stream, client.key, client.only_referenced) == (
        "book/client",
        "clients",
        ("id",),
        True,
    )
    assert (address.stream, address.key, address.parent) == ("addresses", None, ("client_id",))
    assert (book.stream, book.only_referenced) == (None, False)
    reference = _child(_child(book, "order"), "client")
    assert isinstance(reference, MappingLeaf)
    assert reference.references == "book/client"


def _leaf(mapping: DocumentMapping, path: str) -> MappingLeaf:
    """The leaf at `path`: the names from the root down, `/` between them, `@`
    before an attribute."""
    node: MappingNode | MappingLeaf = mapping.document
    for name in path.split("/"):
        assert isinstance(node, MappingNode)
        [node] = [
            child
            for child in node.children
            if (
                f"@{child.name}"
                if isinstance(child, MappingLeaf) and child.is_attribute
                else child.name
            )
            == name
        ]
    assert isinstance(node, MappingLeaf)
    return node


@pytest.mark.parametrize("case", _VALUES, ids=_case_id)
def test_a_leaf_gives_its_value_for_a_record(case: dict[str, JsonValue]) -> None:
    mapping = _parse(case)
    split = case["split"]
    run = mapping.run(
        started_at=datetime.fromisoformat(str(case["started_at"])),
        split=split if isinstance(split, str) else None,
    )
    value = _leaf(mapping, str(case["leaf"])).value(
        cast("dict[str, JsonValue]", case["record"]), run
    )
    if "kept" in case:
        assert value == Kept(case["kept"])
    else:
        assert isinstance(value, Rejected)


def test_a_leaf_with_a_table_is_a_key_of_a_dict() -> None:
    leaf = _leaf(_checked({"root": {"code": {"value": "A", "table": {"A": "x"}}}}), "root/code")
    assert {leaf: "kept"}[leaf] == "kept"


@pytest.mark.parametrize("case", _CONSTANTS, ids=_case_id)
def test_a_leaf_tells_the_values_it_writes_without_a_record(case: dict[str, JsonValue]) -> None:
    leaf = _leaf(_parse(case), str(case["leaf"]))
    assert (list(leaf.constants), leaf.reads_record) == (case["constants"], case["reads_record"])


@pytest.mark.parametrize("case", _TEXTS, ids=_case_id)
def test_a_value_reads_as_the_text_every_library_writes(case: dict[str, JsonValue]) -> None:
    assert as_text(case["value"]) == case["text"]


def test_a_run_without_time_zone_is_refused() -> None:
    mapping = _checked({"note": {"text": {"value": "x"}}})
    with pytest.raises(ValueError, match=r"^started_at needs a time zone$"):
        mapping.run(started_at=datetime(2026, 12, 8, 3, 0), split=None)


def _element(element: DocumentElement) -> JsonValue:
    """An element as the contract writes it: its node, its values that are not
    null (`@` before an attribute), and its children in the order of the mapping."""
    values: dict[str, JsonValue] = {
        (f"@{leaf.name}" if leaf.is_attribute else leaf.name): value
        for leaf, value in element.values
        if value is not None
    }
    children: list[JsonValue] = [_element(child) for group in element.children for child in group]
    return {"node": element.node.name, "values": values, "children": children}


def _refuses(rule: JsonValue) -> Refuses | None:
    """The rule of a case: an element is refused when more than one of `leaves`
    has a value, as when a record fills two branches of a choice."""
    if not isinstance(rule, dict):
        return None
    leaves = set(cast("list[str]", rule["leaves"]))
    reason = str(rule["reason"])

    def refuses(_: MappingNode, values: tuple[tuple[MappingLeaf, JsonValue], ...]) -> str | None:
        filled = [leaf for leaf, value in values if leaf.path in leaves and value is not None]
        return reason if len(filled) > 1 else None

    return refuses


@pytest.mark.parametrize("case", _DOCUMENTS, ids=_case_id)
def test_a_mapping_resolves_its_records_into_files(
    case: dict[str, JsonValue], tmp_path: Path
) -> None:
    mapping = _parse(case)
    required = set(cast("list[str]", case["required"]))
    streams = cast("dict[str, list[dict[str, JsonValue]]]", case["streams"])
    with mapping.resolve(
        workdir=tmp_path,
        started_at=datetime.fromisoformat(str(case["started_at"])),
        required=lambda leaf: leaf.path in required,
        refuses=_refuses(case.get("refuses")),
    ) as resolution:
        for stream, records in streams.items():
            resolution.load(stream, records)
        files = [
            {
                "name": file.name,
                "split": file.split,
                "document": [_element(element) for element in file.document],
            }
            for file in resolution.files()
        ]
        rejections = [
            {"stream": rejection.stream, "record": rejection.record}
            for rejection in resolution.rejections()
        ]
    assert files == case["files"]
    expected = cast("list[JsonValue]", case["rejections"])
    assert sorted(map(json.dumps, rejections)) == sorted(map(json.dumps, expected))


def test_a_record_under_a_rejected_record_says_so(tmp_path: Path) -> None:
    mapping = _checked(
        {
            "orders": {
                "order": {
                    "from": "orders",
                    "key": ["id"],
                    "@state": {"column": "state", "table": {"A": "OPEN"}},
                    "line": {"from": "lines", "parent": {"order": "order_id"}, "@n": {"value": 1}},
                }
            }
        },
        orders=["id", "state"],
        lines=["order_id"],
    )
    started = datetime.fromisoformat("2026-12-08T02:00:00Z")
    with mapping.resolve(workdir=tmp_path, started_at=started, required=lambda _: False) as found:
        found.load("orders", [{"id": 2, "state": "X"}])
        found.load("lines", [{"order_id": 2}])
        reasons = {rejection.stream: rejection.reason for rejection in found.rejections()}
    assert reasons == {
        "orders": "orders/order/@state: 'X' is not in the table",
        "lines": "orders/order/line: its parent is rejected",
    }


def test_a_node_of_more_records_than_one_batch_writes_them_all(tmp_path: Path) -> None:
    mapping = _checked(
        {"orders": {"order": {"from": "orders", "key": ["id"], "@id": {"column": "id"}}}},
        orders=["id"],
    )
    started = datetime.fromisoformat("2026-12-08T02:00:00Z")
    with mapping.resolve(workdir=tmp_path, started_at=started, required=lambda _: False) as found:
        found.load("orders", [{"id": n} for n in range(2500)])
        [file] = found.files()
        ids = [
            _element(order) for root in file.document for group in root.children for order in group
        ]
    assert ids == [{"node": "order", "values": {"@id": n}, "children": []} for n in range(2500)]


def _split_files(tmp_path: Path, name: str, agencies: list[str]) -> list[str | None]:
    mapping = DocumentMapping.parse(
        {
            "version": 1,
            "files": {"split_by": {"from": "bookings", "column": "agency"}, "name": name},
            "document": {"file": {"booking": {"from": "bookings", "@id": {"column": "agency"}}}},
        },
        columns={"bookings": frozenset({"agency"})},
        variables={},
        timezone=None,
    )
    started = datetime.fromisoformat("2026-12-08T02:00:00Z")
    with mapping.resolve(workdir=tmp_path, started_at=started, required=lambda _: False) as found:
        found.load("bookings", [{"agency": agency} for agency in agencies])
        return [file.name for file in found.files()]


def test_two_files_of_the_same_name_fail_the_resolution(tmp_path: Path) -> None:
    with pytest.raises(ResolutionError, match=r"out_a_b\.xml"):
        _split_files(tmp_path, "out_{split}.xml", ["a/b", "a b"])


def test_a_file_name_of_255_bytes_is_kept_one_more_fails(tmp_path: Path) -> None:
    assert _split_files(tmp_path, "{split}", ["a" * 255]) == ["a" * 255]
    with pytest.raises(ResolutionError, match="255"):
        _split_files(tmp_path, "{split}", ["a" * 256])


@pytest.mark.parametrize("split", ["..", ".", ""])
def test_a_file_name_that_names_a_folder_or_nothing_fails_the_resolution(
    tmp_path: Path, split: str
) -> None:
    with pytest.raises(ResolutionError, match=rf"file name '{re.escape(split)}' names no file"):
        _split_files(tmp_path, "{split}", [split])


def test_a_file_name_with_dots_that_names_a_file_is_kept(tmp_path: Path) -> None:
    assert _split_files(tmp_path, "{split}", ["...", "a.", ".a"]) == ["...", "a.", ".a"]


def _left_out(
    tmp_path: Path,
    document: JsonValue,
    streams: dict[str, list[dict[str, JsonValue]]],
    *,
    files: JsonValue = None,
    required: frozenset[str] = frozenset(),
) -> list[tuple[str, JsonValue, JsonValue, str]]:
    """Each record left out: its stream, record, key and reason, sorted."""
    value: dict[str, JsonValue] = {"version": 1, "document": document}
    if files is not None:
        value["files"] = files
    mapping = DocumentMapping.parse(
        value,
        columns={stream: frozenset(records[0]) for stream, records in streams.items()},
        variables={"kind": "B"},
        timezone=None,
    )
    started = datetime.fromisoformat("2026-12-08T02:00:00Z")
    with mapping.resolve(
        workdir=tmp_path, started_at=started, required=lambda leaf: leaf.path in required
    ) as found:
        for stream, records in streams.items():
            found.load(stream, records)
        return sorted(
            (
                (r.stream, cast("JsonValue", r.record), cast("JsonValue", r.key), r.reason)
                for r in found.rejections()
            ),
            key=json.dumps,
        )


def test_each_record_left_out_has_its_key_and_reason(tmp_path: Path) -> None:
    left_out = _left_out(
        tmp_path,
        {
            "book": {
                "client": {"from": "clients", "key": ["id"], "@id": {"column": "id"}},
                "order": {
                    "from": "orders",
                    "key": ["id"],
                    "@client": {"column": "client", "references": "client"},
                    "@day": {"column": "day", "add_months": 1},
                    "@kind": {"column": "kind", "table": {"A": "a"}},
                    "line": {"from": "lines", "parent": {"order": "order"}, "@n": {"value": 1}},
                },
            }
        },
        {
            "clients": [{"id": "C1"}],
            "orders": [
                {"id": "o1", "client": "C9", "day": "2026-01-01", "kind": "A"},
                {"id": "o2", "client": "C1", "day": "day", "kind": "A"},
                {"id": "o3", "client": "C1", "day": "2026-01-01", "kind": "Z"},
                {"id": "o4", "client": "C1", "day": "2026-01-01", "kind": "A"},
                {"id": "o4", "client": "C1", "day": "2026-02-01", "kind": "A"},
            ],
            "lines": [{"order": "o3"}, {"order": "o5"}],
        },
    )
    order = {"client": "C1", "day": "2026-01-01", "kind": "A"}
    assert left_out == sorted(
        [
            (
                "orders",
                {"id": "o1", **order, "client": "C9"},
                {"id": "o1"},
                "book/order/@client: 'C9' is not a key of book/client",
            ),
            (
                "orders",
                {"id": "o2", **order, "day": "day"},
                {"id": "o2"},
                "book/order/@day: 'day' is not a date YYYY-MM-DD",
            ),
            (
                "orders",
                {"id": "o3", **order, "kind": "Z"},
                {"id": "o3"},
                "book/order/@kind: 'Z' is not in the table",
            ),
            (
                "orders",
                {"id": "o4", **order, "day": "2026-02-01"},
                {"id": "o4"},
                "book/order: its key is the key of another record, other values",
            ),
            ("lines", {"order": "o3"}, None, "book/order/line: its parent is rejected"),
            ("lines", {"order": "o5"}, None, "book/order/line: its parent is not found"),
        ],
        key=json.dumps,
    )


def test_a_chain_of_references_left_out_leaves_out_every_record_under_it(tmp_path: Path) -> None:
    left_out = _left_out(
        tmp_path,
        {
            "rows": {
                "r": {
                    "from": "rows",
                    "key": ["id"],
                    "@next": {"column": "next", "references": "r"},
                    "line": {"from": "lines", "parent": {"r": "row"}, "@n": {"column": "n"}},
                }
            }
        },
        {
            "rows": [{"id": 1, "next": 2}, {"id": 2, "next": 3}],
            "lines": [{"row": 1, "n": "a"}],
        },
    )
    assert left_out == sorted(
        [
            ("rows", {"id": 1, "next": 2}, {"id": 1}, "rows/r/@next: 2 is not a key of rows/r"),
            ("rows", {"id": 2, "next": 3}, {"id": 2}, "rows/r/@next: 3 is not a key of rows/r"),
            ("lines", {"row": 1, "n": "a"}, None, "rows/r/line: its parent is rejected"),
        ],
        key=json.dumps,
    )


def test_the_reasons_of_a_split_value_and_of_a_value_the_target_needs(tmp_path: Path) -> None:
    left_out = _left_out(
        tmp_path,
        {
            "file": {
                "booking": {"from": "bookings", "key": ["id"], "box": {"@to": {"column": "to"}}}
            }
        },
        {
            "bookings": [
                {"id": 1, "agency": None, "to": "x"},
                {"id": 2, "agency": "C7", "to": None},
            ]
        },
        files={"split_by": {"from": "bookings", "column": "agency"}},
        required=frozenset({"file/booking/box/@to"}),
    )
    assert [(record, reason) for _, record, _, reason in left_out] == [
        ({"id": 1, "agency": None, "to": "x"}, "file/booking: its split value agency is null"),
        (
            {"id": 2, "agency": "C7", "to": None},
            "file/booking/box/@to: it is null, and the target needs it",
        ),
    ]


def test_a_leaf_reads_the_variables_of_the_flow_while_records_are_sorted(tmp_path: Path) -> None:
    left_out = _left_out(
        tmp_path,
        {
            "book": {
                "order": {
                    "from": "orders",
                    "key": ["id"],
                    "@kind": {"var": "kind", "table": {"A": "a"}},
                }
            }
        },
        {"orders": [{"id": 1}]},
    )
    assert [reason for *_, reason in left_out] == ["book/order/@kind: 'B' is not in the table"]


def test_the_database_lives_in_the_workdir_while_the_resolution_is_open(tmp_path: Path) -> None:
    mapping = _checked({"note": {"text": {"value": "x"}}})
    started = datetime.fromisoformat("2026-12-08T02:00:00Z")
    with mapping.resolve(workdir=tmp_path, started_at=started, required=lambda _: False):
        [database] = tmp_path.iterdir()
        assert database.name.startswith("mapping-")
        assert database.suffix == ".sqlite"
    assert list(tmp_path.iterdir()) == []


def test_a_refused_mapping_says_every_problem_in_its_message() -> None:
    with pytest.raises(DocumentMappingError) as refused:
        DocumentMapping.parse({"title": "x"}, columns={}, variables={}, timezone=None)
    assert str(refused.value) == "title: unknown_key; version: version; document: missing_key"
    with pytest.raises(DocumentMappingError) as refused:
        DocumentMapping.parse([1], columns={}, variables={}, timezone=None)
    assert str(refused.value) == "/: version"


def test_escaped_names_and_the_document_node() -> None:
    mapping = _checked(
        {"=key": {"=from": {"from": "rows", "key": ["id"], "=value": {"column": "id"}}}},
        rows=["id"],
    )
    assert (mapping.document.name, mapping.document.path) == ("", "")
    [top] = mapping.document.children
    assert isinstance(top, MappingNode)
    [row] = top.children
    assert isinstance(row, MappingNode)
    [leaf] = row.children
    assert (top.name, top.path, row.name, row.path) == ("key", "key", "from", "key/from")
    assert isinstance(leaf, MappingLeaf)
    assert (leaf.name, leaf.path) == ("value", "key/from/value")


def test_a_record_the_action_refuses_says_where_and_why(tmp_path: Path) -> None:
    person: JsonValue = {"from": "people", "key": ["id"], "@id": {"column": "id"}}
    mapping = _checked({"people": {"person": person}}, people=["id"])
    started = datetime.fromisoformat("2026-12-08T02:00:00Z")
    with mapping.resolve(
        workdir=tmp_path,
        started_at=started,
        required=lambda _: False,
        refuses=lambda node, values: f"{node.name} {[value for _, value in values]}",
    ) as found:
        found.load("people", [{"id": 1}])
        assert [rejection.reason for rejection in found.rejections()] == [
            "people/person: person [1]"
        ]
