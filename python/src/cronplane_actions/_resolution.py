"""Level 3 of a mapping: the records of each stream, kept on disk, resolved
into the files of the document and the records rejected."""

from __future__ import annotations

import hashlib
import itertools
import json
import os
import re
import tempfile
from collections.abc import Callable, Iterable, Iterator, Mapping
from dataclasses import dataclass
from datetime import datetime
from enum import IntEnum
from pathlib import Path
from types import TracebackType
from typing import TYPE_CHECKING, Final, Self, TypeAlias

from ._errors import ActionError
from ._json import JsonValue
from ._mapping_tree import (
    Kept,
    LeafValue,
    MappingLeaf,
    MappingNode,
    Rejected,
    as_text,
    fill_variables,
)

if TYPE_CHECKING:
    from ._mapping import DocumentMapping
    from ._mapping_tree import MappingRun, Refuses


#: What a file name may not hold: anything but `[A-Za-z0-9._-]`.
_UNSAFE: Final = re.compile(r"[^A-Za-z0-9._-]")
#: The names that are no file of the workdir: the workdir itself, its parent, nothing.
_NO_FILE: Final = frozenset({".", "..", ""})
#: The records of a node the plan reads before it writes their rows.
_BATCH: Final = 1000
#: A row of `entries`: node, n, key, parent, split, digest, state.
_Entry: TypeAlias = tuple[str, int, str | None, str | None, str | None, bytes | None, int]
#: A row of `refs`: node, n, leaf, target, key.
_Ref: TypeAlias = tuple[str, int, str, str, str]


#: The longest file name, in UTF-8 bytes: what most file systems take.
MAX_FILE_NAME_BYTES: Final = 255


class ResolutionError(ActionError):
    """The records cannot be written as the mapping says: two files of one
    name, or a name too long."""


@dataclass(frozen=True)
class DocumentElement:
    """One element of a file: a node of the mapping for one record."""

    node: MappingNode
    #: The value of each leaf of the node, in the order of the mapping.
    values: tuple[tuple[MappingLeaf, JsonValue], ...]
    #: One group per node child, in the order of the mapping: its elements.
    children: tuple[Iterable[DocumentElement], ...]


@dataclass(frozen=True)
class DocumentFile:
    """One file of the document: one per value of `files.split_by`, or one."""

    #: Its name from `files.name`, with only `[A-Za-z0-9._-]`; `None` without one.
    name: str | None
    #: The value of `files.split_by` it holds; `None` without one.
    split: str | None
    #: The elements at the top of the document, produced as they are read.
    document: Iterable[DocumentElement]


@dataclass(frozen=True)
class Rejection:
    """A record the document leaves out, and why (`rejected/` of §18.1)."""

    stream: str
    record: Mapping[str, JsonValue]
    #: The key of the record, when its node has one.
    key: Mapping[str, JsonValue] | None
    reason: str


class _State(IntEnum):
    """What becomes of a record of a repeated node."""

    #: Not written: it is rejected.
    LEFT_OUT = 0
    #: Written, as its element.
    KEPT = 1
    #: Not written, and not rejected: an earlier record of its key writes the same element.
    MERGED = 2


_SCHEMA: Final = (
    "CREATE TABLE records (stream TEXT, n INTEGER, record TEXT, PRIMARY KEY (stream, n))",
    "CREATE TABLE entries (node TEXT, n INTEGER, key TEXT, parent TEXT, split TEXT,"
    " digest BLOB, state INTEGER, PRIMARY KEY (node, n))",
    # `state` finds the kept record of a key that many merged records share.
    "CREATE INDEX entries_key ON entries (node, key, state, n)",
    "CREATE INDEX entries_parent ON entries (node, parent, n)",
    "CREATE INDEX entries_split ON entries (node, split, state, n)",
    "CREATE TABLE refs (node TEXT, n INTEGER, leaf TEXT, target TEXT, key TEXT)",
    "CREATE INDEX refs_record ON refs (node, n)",
    "CREATE INDEX refs_target ON refs (target, key)",
    "CREATE TABLE rejections (stream TEXT, n INTEGER, node TEXT, reason TEXT,"
    " PRIMARY KEY (stream, n))",
    "CREATE TABLE written (file INTEGER, node TEXT, n INTEGER, wave INTEGER,"
    " PRIMARY KEY (file, node, n))",
    "CREATE INDEX written_wave ON written (file, node, wave, n)",
    # The keys of the records left out, in order: a check reads only those
    # left out since it last ran.
    "CREATE TABLE dropped (seq INTEGER PRIMARY KEY, node TEXT, key TEXT)",
    "CREATE INDEX dropped_node ON dropped (node, seq)",
)


# A check reads every record once, then only those under, or referencing, a
# record left out since it last ran: `CROSS JOIN` starts from `dropped`, so a
# chain of references left out one by one costs its length, not its square.
_ORPHANS: Final = (
    "SELECT c.n, EXISTS (SELECT 1 FROM entries p WHERE p.node = ? AND p.key = c.parent)"
    " FROM entries c WHERE c.node = ? AND c.state = ?"
    " AND NOT EXISTS (SELECT 1 FROM entries p WHERE p.node = ? AND p.key = c.parent"
    " AND p.state = ?) ORDER BY c.n"
)
_ORPHANS_SINCE: Final = (
    "SELECT DISTINCT c.n, EXISTS (SELECT 1 FROM entries p WHERE p.node = ?"
    " AND p.key = c.parent) FROM dropped d CROSS JOIN entries c"
    " ON d.node = ? AND d.seq > ? AND c.parent = d.key WHERE c.node = ?"
    " AND c.state = ? AND NOT EXISTS (SELECT 1 FROM entries p WHERE p.node = ?"
    " AND p.key = c.parent AND p.state = ?) ORDER BY c.n"
)
_BROKEN: Final = (
    "SELECT r.n, r.leaf, r.target, r.key FROM refs r"
    " JOIN entries e ON e.node = r.node AND e.n = r.n WHERE r.node = ? AND e.state = ?"
    " AND NOT EXISTS (SELECT 1 FROM entries t WHERE t.node = r.target"
    " AND t.key = r.key AND t.state = ?) ORDER BY r.rowid"
)
_BROKEN_SINCE: Final = (
    "SELECT DISTINCT r.rowid, r.n, r.leaf, r.target, r.key FROM dropped d"
    " CROSS JOIN refs r ON r.target = d.node AND r.key = d.key"
    " CROSS JOIN entries e ON e.node = r.node AND e.n = r.n"
    " WHERE d.seq > ? AND r.node = ? AND e.state = ?"
    " AND NOT EXISTS (SELECT 1 FROM entries t WHERE t.node = r.target"
    " AND t.key = r.key AND t.state = ?) ORDER BY r.rowid"
)


# The queries below start from the records a file writes (`written`), then follow
# an index: their cost follows the size of the file, not of the streams. Each
# pass reads only the records the pass before added (`wave`).
# `CROSS JOIN` keeps that order: SQLite never reorders it.

#: Adds to a file the records of a node that a record it writes references.
_WRITE_REFERENCED: Final = (
    "INSERT OR IGNORE INTO written SELECT ?, t.node, t.n, ? FROM written w"
    " CROSS JOIN refs r ON r.node = w.node AND r.n = w.n"
    " CROSS JOIN entries t ON t.node = r.target AND t.key = r.key"
    " WHERE w.file = ? AND w.node = ? AND w.wave = ? AND r.target = ? AND t.state = ?"
)
#: Adds to a file the records of a node under a record it writes.
_WRITE_UNDER: Final = (
    "INSERT OR IGNORE INTO written SELECT ?, c.node, c.n, ? FROM written w"
    " CROSS JOIN entries p ON p.node = w.node AND p.n = w.n"
    " CROSS JOIN entries c ON c.node = ? AND c.parent = p.key"
    " WHERE w.file = ? AND w.node = ? AND w.wave = ? AND p.state = ? AND c.state = ?"
)
#: `_WRITE_UNDER`, for an `only_referenced` node: referenced too. It reads every
#: wave: the record that references a child can come after its parent.
_WRITE_UNDER_REFERENCED: Final = (
    "INSERT OR IGNORE INTO written SELECT ?, c.node, c.n, ? FROM written w"
    " CROSS JOIN entries p ON p.node = w.node AND p.n = w.n"
    " CROSS JOIN entries c ON c.node = ? AND c.parent = p.key"
    " WHERE w.file = ? AND w.node = ? AND w.wave <= ? AND p.state = ? AND c.state = ?"
    " AND EXISTS (SELECT 1 FROM refs r CROSS JOIN written v"
    " ON v.file = w.file AND v.node = r.node AND v.n = r.n"
    " WHERE r.target = c.node AND r.key = c.key)"
)
#: The records of a node a file writes under one record: by the index of parents.
_UNDER: Final = (
    "SELECT r.record FROM entries e"
    " CROSS JOIN written w ON w.file = ? AND w.node = e.node AND w.n = e.n"
    " CROSS JOIN records r ON r.stream = ? AND r.n = e.n"
    " WHERE e.node = ? AND e.parent = ? ORDER BY e.n"
)
#: The records of a node at the top a file writes.
_TOP: Final = (
    "SELECT r.record FROM written w CROSS JOIN records r ON r.stream = ? AND r.n = w.n"
    " WHERE w.file = ? AND w.node = ? ORDER BY w.n"
)


class Resolution:
    """The records of a run, kept in a database on disk while it is open."""

    def __init__(
        self,
        mapping: DocumentMapping,
        workdir: Path,
        started_at: datetime,
        required: Callable[[MappingLeaf], bool],
        refuses: Refuses | None = None,
    ) -> None:
        import sqlite3  # noqa: PLC0415 - loaded only by the actions that resolve

        self._mapping = mapping
        self._started_at = started_at
        self._required = required
        self._refuses = refuses
        self._nodes = list(_repeated(mapping.document, None))
        self._referrers = _referrers(self._nodes)
        handle, name = tempfile.mkstemp(prefix="mapping-", suffix=".sqlite", dir=workdir)
        os.close(handle)
        self._path = Path(name)
        self._db = sqlite3.connect(self._path)
        # The database lives only while the resolution is open: no journal, no wait on the disk.
        self._db.execute("PRAGMA journal_mode = OFF")
        self._db.execute("PRAGMA synchronous = OFF")
        for statement in _SCHEMA:
            self._db.execute(statement)
        self._planned = False
        #: For each check of a node, the last record left out it has read.
        self._checked: dict[tuple[str, str], int] = {}

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self,
        kind: type[BaseException] | None,
        error: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        self._db.close()
        self._path.unlink(missing_ok=True)

    def load(self, stream: str, records: Iterable[Mapping[str, JsonValue]]) -> None:
        """Keeps the records of `stream`, in their order."""
        (start,) = self._db.execute(
            "SELECT COUNT(*) FROM records WHERE stream = ?", (stream,)
        ).fetchone()
        self._db.executemany(
            "INSERT INTO records VALUES (?, ?, ?)",
            (
                (stream, start + n, json.dumps(record, ensure_ascii=False))
                for n, record in enumerate(records)
            ),
        )

    def files(self) -> Iterator[DocumentFile]:
        """The files of the document: one per value of `files.split_by`, in the
        order it first appears, or one."""
        self._plan()
        splits: list[str | None] = [None]
        if self._mapping.split_by is not None:
            splits = list(self._splits())
        names: set[str] = set()
        for index, split in enumerate(splits):
            file = self._file(index, split)
            if file.name is not None:
                if file.name in _NO_FILE:
                    raise ResolutionError(f"file name {file.name!r} names no file")
                if len(file.name.encode()) > MAX_FILE_NAME_BYTES:
                    raise ResolutionError(
                        f"file name {file.name!r} is longer than {MAX_FILE_NAME_BYTES} bytes"
                    )
                if file.name in names:
                    raise ResolutionError(f"two files are named {file.name!r}")
                names.add(file.name)
            yield file

    def rejections(self) -> Iterator[Rejection]:
        """The records left out, each once."""
        self._plan()
        keys = {node.path: node.key for node, _ in self._nodes}
        for stream, node, reason, text in self._db.execute(
            "SELECT j.stream, j.node, j.reason, r.record FROM rejections j"
            " JOIN records r ON r.stream = j.stream AND r.n = j.n ORDER BY j.stream, j.n"
        ):
            record: dict[str, JsonValue] = json.loads(text)
            columns = keys.get(node)
            key = {column: record.get(column) for column in columns} if columns else None
            yield Rejection(stream, record, key, reason)

    def _splits(self) -> Iterator[str]:
        """The split values of the kept records, in the order each first appears:
        only the nodes at the top that read the stream split have one."""
        for (split,) in self._db.execute(
            "SELECT split FROM entries WHERE state = ? AND split IS NOT NULL"
            " GROUP BY split ORDER BY MIN(n)",
            (_State.KEPT,),
        ):
            yield split

    def _plan(self) -> None:
        """Works out once which records each repeated node keeps, merges and
        leaves out."""
        if self._planned:
            return
        self._planned = True
        run = self._mapping.run(started_at=self._started_at, split=None)
        for node, owner in self._nodes:
            self._enter(node, owner, run)
            if node.key:
                self._merge(node)
        while self._unlink():
            pass

    def _enter(self, node: MappingNode, owner: MappingNode | None, run: MappingRun) -> None:
        """Writes the entries of the records of `node`, each with what its own
        values make of it."""
        split_by = self._mapping.split_by
        splits = split_by is not None and owner is None and node.stream == split_by[0]
        stream = node.stream or ""
        leaves = tuple(_leaves(node))
        records = self._records(stream)
        while batch := list(itertools.islice(records, _BATCH)):
            entries: list[_Entry] = []
            refs: list[_Ref] = []
            for n, record in batch:
                values = tuple((leaf, leaf.value(record, run)) for leaf in leaves)
                reason = _fault(node, record, values, self._required)
                if reason is None and self._refuses is not None:
                    refused = self._refuses(
                        node, tuple((leaf, _kept(value)) for leaf, value in values)
                    )
                    reason = f"{node.path}: {refused}" if refused is not None else None
                split = record.get(split_by[1]) if split_by is not None and splits else None
                if reason is None and splits and split is None:
                    reason = (
                        f"{node.path}: its split value {split_by[1] if split_by else ''} is null"
                    )
                state = _State.KEPT if reason is None else _State.LEFT_OUT
                entries.append(
                    (
                        node.path,
                        n,
                        _join(_values(record, node.key)) if node.key else None,
                        _join(_values(record, node.parent or ())) if owner else None,
                        as_text(split) if split is not None else None,
                        _digest(values) if node.key and reason is None else None,
                        state,
                    )
                )
                if reason is not None:
                    self._reject(stream, n, node, reason)
                for leaf, value in values:
                    kept = _kept(value)
                    if leaf.references and kept is not None:
                        refs.append((node.path, n, leaf.path, leaf.references, _join((kept,))))
            self._db.executemany("INSERT INTO entries VALUES (?, ?, ?, ?, ?, ?, ?)", entries)
            self._db.executemany("INSERT INTO refs VALUES (?, ?, ?, ?, ?)", refs)

    def _merge(self, node: MappingNode) -> None:
        """Merges the records of one key that write the first one's values, and
        leaves out those that write other values. One pass, in the order of keys."""
        merged: list[tuple[int, str, int]] = []
        other: list[int] = []
        first: tuple[str, bytes] | None = None
        for key, n, digest in self._db.execute(
            "SELECT key, n, digest FROM entries WHERE node = ? AND state = ? ORDER BY key, n",
            (node.path, _State.KEPT),
        ):
            if first is None or first[0] != key:
                first = (key, digest)
            elif first[1] == digest:
                merged.append((_State.MERGED, node.path, n))
            else:
                other.append(n)
        self._db.executemany("UPDATE entries SET state = ? WHERE node = ? AND n = ?", merged)
        reason = f"{node.path}: its key is the key of another record, other values"
        for n in other:
            self._leave_out(node, n, reason)

    def _unlink(self) -> bool:
        """Leaves out the kept records whose parent or reference is not kept;
        whether it left one out."""
        dropped = False
        for node, owner in self._nodes:
            if owner is not None:
                for n, lost in self._orphans(node, owner, self._since(node, "parent")):
                    found = "rejected" if lost else "not found"
                    self._leave_out(node, n, f"{node.path}: its parent is {found}")
                    dropped = True
            for n, leaf, target, key in self._broken(node, self._since(node, "references")):
                [value] = json.loads(key)
                self._leave_out(node, n, f"{leaf}: {value!r} is not a key of {target}")
                dropped = True
        return dropped

    def _since(self, node: MappingNode, check: str) -> int | None:
        """The last record left out that `check` of `node` has read, `None` the
        first time; marks every record left out so far as read."""
        (last,) = self._db.execute("SELECT COALESCE(MAX(seq), 0) FROM dropped").fetchone()
        since = self._checked.get((node.path, check))
        self._checked[(node.path, check)] = last
        return since

    def _orphans(
        self, node: MappingNode, owner: MappingNode, since: int | None
    ) -> list[tuple[int, int]]:
        """The kept records of `node` whose parent is not kept: all of them the
        first time, then those under a record left out since."""
        kept = (node.path, _State.KEPT, owner.path, _State.KEPT)
        if since is None:
            return self._db.execute(_ORPHANS, (owner.path, *kept)).fetchall()
        return self._db.execute(_ORPHANS_SINCE, (owner.path, owner.path, since, *kept)).fetchall()

    def _broken(self, node: MappingNode, since: int | None) -> list[tuple[int, str, str, str]]:
        """The references of the kept records of `node` to a key no record
        keeps: all of them the first time, then those to a record left out since."""
        kept = (node.path, _State.KEPT, _State.KEPT)
        if since is None:
            return self._db.execute(_BROKEN, kept).fetchall()
        rows = self._db.execute(_BROKEN_SINCE, (since, *kept))
        return [(n, leaf, target, key) for _, n, leaf, target, key in rows]

    def _leave_out(self, node: MappingNode, n: int, reason: str) -> None:
        self._db.execute(
            "UPDATE entries SET state = ? WHERE node = ? AND n = ?",
            (_State.LEFT_OUT, node.path, n),
        )
        self._db.execute(
            "INSERT INTO dropped (node, key) SELECT node, key FROM entries"
            " WHERE node = ? AND n = ? AND key IS NOT NULL",
            (node.path, n),
        )
        self._reject(node.stream or "", n, node, reason)

    def _reject(self, stream: str, n: int, node: MappingNode, reason: str) -> None:
        self._db.execute(
            "INSERT OR IGNORE INTO rejections VALUES (?, ?, ?, ?)", (stream, n, node.path, reason)
        )

    def _file(self, index: int, split: str | None) -> DocumentFile:
        run = self._mapping.run(started_at=self._started_at, split=split)
        self._write(index, split)
        top = (
            element
            for node in self._mapping.document.children
            if isinstance(node, MappingNode)
            for element in self._group(node, {}, None, _FileRun(index, run))
        )
        return DocumentFile(_file_name(self._mapping.file_name, run), split, top)

    def _write(self, index: int, split: str | None) -> None:
        """Lists the records file `index` writes: those of its split value (all
        without one), those under them, and those they reference."""
        split_by = self._mapping.split_by
        for node, owner in self._nodes:
            if owner is not None or node.only_referenced:
                continue
            if split is not None and split_by is not None and node.stream == split_by[0]:
                self._db.execute(
                    "INSERT INTO written SELECT ?, node, n, 0 FROM entries"
                    " WHERE node = ? AND state = ? AND split = ?",
                    (index, node.path, _State.KEPT, split),
                )
            else:
                self._db.execute(
                    "INSERT INTO written SELECT ?, node, n, 0 FROM entries"
                    " WHERE node = ? AND state = ?",
                    (index, node.path, _State.KEPT),
                )
        wave = 0
        before = -1
        while before != self._db.total_changes:
            before = self._db.total_changes
            for node, owner in self._nodes:
                self._write_more(index, node, owner, wave)
            wave += 1

    def _write_more(
        self, index: int, node: MappingNode, owner: MappingNode | None, wave: int
    ) -> None:
        """Adds, as wave `wave + 1`, the records of `node` under a record of
        wave `wave`, or, with `only_referenced`, that one references."""
        if owner is None and node.only_referenced:
            for referrer in self._referrers.get(node.path, ()):
                self._db.execute(
                    _WRITE_REFERENCED,
                    (index, wave + 1, index, referrer, wave, node.path, _State.KEPT),
                )
        elif owner is not None:
            query = _WRITE_UNDER_REFERENCED if node.only_referenced else _WRITE_UNDER
            self._db.execute(
                query,
                (index, wave + 1, node.path, index, owner.path, wave, _State.KEPT, _State.KEPT),
            )

    def _group(
        self,
        node: MappingNode,
        record: Mapping[str, JsonValue],
        owner: MappingNode | None,
        file: _FileRun,
    ) -> Iterator[DocumentElement]:
        """The elements of `node` under the element of `record`, a record of the
        repeated node `owner`: one for each written record of its stream under
        `record` when it is repeated, else one for `record`."""
        if node.stream is None:
            yield self._element(node, record, owner, file)
            return
        if owner is not None and owner.key:
            parent = _join(_values(record, owner.key))
            rows = self._db.execute(_UNDER, (file.index, node.stream, node.path, parent))
        else:
            rows = self._db.execute(_TOP, (node.stream, file.index, node.path))
        for (text,) in rows:
            yield self._element(node, json.loads(text), node, file)

    def _element(
        self,
        node: MappingNode,
        record: Mapping[str, JsonValue],
        owner: MappingNode | None,
        file: _FileRun,
    ) -> DocumentElement:
        values = tuple(
            (leaf, _kept(leaf.value(record, file.run)))
            for leaf in node.children
            if isinstance(leaf, MappingLeaf)
        )
        groups = tuple(
            self._group(child, record, owner, file)
            for child in node.children
            if isinstance(child, MappingNode)
        )
        return DocumentElement(node, values, groups)

    def _records(self, stream: str) -> Iterator[tuple[int, dict[str, JsonValue]]]:
        for n, text in self._db.execute(
            "SELECT n, record FROM records WHERE stream = ? ORDER BY n", (stream,)
        ):
            yield n, json.loads(text)


@dataclass(frozen=True)
class _FileRun:
    """The file being written: its number in the database, and its run."""

    index: int
    run: MappingRun


def _repeated(
    node: MappingNode, owner: MappingNode | None
) -> Iterator[tuple[MappingNode, MappingNode | None]]:
    """The repeated nodes under `node`, each with the repeated node above it
    (`owner` at first), a node before the nodes under it."""
    for child in node.children:
        if isinstance(child, MappingNode):
            if child.stream is not None:
                yield child, owner
            yield from _repeated(child, child if child.stream is not None else owner)


def _fault(
    node: MappingNode,
    record: Mapping[str, JsonValue],
    values: tuple[tuple[MappingLeaf, LeafValue], ...],
    required: Callable[[MappingLeaf], bool],
) -> str | None:
    """Why the element of `record` cannot be written; `None` when it can.
    `values` are those of the leaves of `node` and of its nodes that are not
    repeated."""
    if node.stream is not None and None in _values(record, node.key or ()):
        return f"{node.path}: its key is null"
    for leaf, value in values:
        if isinstance(value, Rejected):
            return f"{leaf.path}: {value.reason}"
        if value.value is None and required(leaf):
            return f"{leaf.path}: it is null, and the target needs it"
    return None


def _referrers(nodes: Iterable[tuple[MappingNode, MappingNode | None]]) -> dict[str, list[str]]:
    """The repeated nodes whose leaves reference each node, by its path: the
    written records that can bring a referenced one into a file."""
    found: dict[str, list[str]] = {}
    for node, _ in nodes:
        for target in dict.fromkeys(leaf.references for leaf in _leaves(node) if leaf.references):
            found.setdefault(target, []).append(node.path)
    return found


def _leaves(node: MappingNode) -> Iterator[MappingLeaf]:
    """The leaves of the element of `node`: its own, and those of its nodes
    that are not repeated."""
    for child in node.children:
        if isinstance(child, MappingLeaf):
            yield child
        elif child.stream is None:
            yield from _leaves(child)


def _digest(values: tuple[tuple[MappingLeaf, LeafValue], ...]) -> bytes:
    """A digest of the values an element writes: two records of one key are
    one element when their digests are equal."""
    found = [_kept(value) for _, value in values]
    return hashlib.sha256(json.dumps(found, ensure_ascii=False).encode()).digest()


def _file_name(template: str | None, run: MappingRun) -> str | None:
    """`files.name` with its variables, keeping only `[A-Za-z0-9._-]`."""
    if template is None:
        return None
    name = fill_variables(template, run)
    return _UNSAFE.sub("_", name)


def _values(record: Mapping[str, JsonValue], columns: Iterable[str]) -> tuple[JsonValue, ...]:
    return tuple(record.get(column) for column in columns)


def _join(values: tuple[JsonValue, ...]) -> str:
    """The text a key, a parent or a reference joins on: JSON, a whole number
    without a fraction, as every library reads it."""
    return json.dumps([_whole(value) for value in values])


def _whole(value: JsonValue) -> JsonValue:
    if isinstance(value, float) and value.is_integer():
        return int(value)
    if isinstance(value, list):
        return [_whole(item) for item in value]
    if isinstance(value, dict):
        return {name: _whole(item) for name, item in value.items()}
    return value


def _kept(value: LeafValue) -> JsonValue:
    return value.value if isinstance(value, Kept) else None
