"""The mapping of records to a document: one tree, the tree of the document,
whose nodes name the streams and columns its values come from. The same
format in every library for actions; it knows nothing of the target format."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, cast

from ._json import JsonValue
from ._mapping_check import LATER, TOP, Check
from ._mapping_tree import (
    Constant,
    DocumentMappingError,
    MappingCode,
    MappingLeaf,
    MappingNode,
    MappingProblem,
    MappingRun,
    Refuses,
)

if TYPE_CHECKING:
    from datetime import datetime
    from pathlib import Path
    from zoneinfo import ZoneInfo

    from ._resolution import Resolution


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
        refuses: Refuses | None = None,
    ) -> Resolution:
        """Level 3: the records of the run, kept in a database in `workdir`
        while the resolution is open, resolved into files and rejections.
        `required` says whether the target needs a value for a leaf;
        `refuses`, why the target refuses the element of a record."""
        from ._resolution import Resolution  # noqa: PLC0415 - sqlite3 only when used

        return Resolution(self, workdir, started_at, required, refuses)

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
        check = Check(
            columns,
            names if split_by is None else names | {"split"},
            timezone,
            split if isinstance(split, str) else None,
        )
        for key, item in value.items():
            if key in LATER:
                check.add(key, MappingCode.RESERVED)
            elif key not in TOP:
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
        # check.document finds a problem in anything but an object.
        return cls(
            variables=dict(variables),
            timezone=timezone,
            document=check.build("", (), cast("dict[str, JsonValue]", document)),
            split_by=(split, str(split_column)) if isinstance(split, str) else None,
            file_name=(
                name
                if isinstance(files, dict) and isinstance(name := files.get("name"), str)
                else None
            ),
        )
