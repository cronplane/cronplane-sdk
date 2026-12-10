"""Times the resolution of a mapping on invented records: bookings, two roles
and two payments each, the people the roles name, products and makers, one
file per agency. Run by hand, never in CI: a time depends on the machine.

    uv run python bench/volume.py 300000 600
"""

from __future__ import annotations

import resource
import sys
import tempfile
import time
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path

from cronplane_actions import DocumentElement, DocumentMapping, JsonValue

_MAPPING: JsonValue = {
    "version": 1,
    "files": {"split_by": {"from": "bookings", "column": "agency"}, "name": "f_{split}.xml"},
    "document": {
        "file": {
            "@to": {"var": "split"},
            "people": {
                "person": {
                    "from": "people",
                    "key": ["id"],
                    "only_referenced": True,
                    "@id": {"column": "id"},
                    "@name": {"column": "name"},
                }
            },
            "bookings": {
                "booking": {
                    "from": "bookings",
                    "key": ["id"],
                    "@id": {"column": "id"},
                    "@product": {"column": "product_id", "references": "product"},
                    "@state": {"column": "state", "table": {"A": "OPEN", "C": "CLOSED"}},
                    "@agency": {"column": "agency", "references": "agency"},
                    "role": {
                        "from": "roles",
                        "parent": {"booking": "booking_id"},
                        "@person": {"column": "person_id", "references": "person"},
                    },
                    "payment": {
                        "from": "payments",
                        "parent": {"booking": "booking_id"},
                        "@amount": {"column": "amount"},
                    },
                }
            },
            "product": {
                "from": "products",
                "key": ["id"],
                "only_referenced": True,
                "@id": {"column": "id"},
                "@maker": {"column": "maker_id", "references": "maker"},
            },
            "maker": {
                "from": "makers",
                "key": ["id"],
                "only_referenced": True,
                "@id": {"column": "id"},
            },
            "agency": {
                "from": "bookings",
                "key": ["agency"],
                "only_referenced": True,
                "@id": {"column": "agency"},
            },
        }
    },
}
_COLUMNS = {
    "people": frozenset({"id", "name"}),
    "bookings": frozenset({"id", "product_id", "state", "agency"}),
    "roles": frozenset({"booking_id", "person_id"}),
    "payments": frozenset({"booking_id", "amount"}),
    "products": frozenset({"id", "maker_id"}),
    "makers": frozenset({"id"}),
}


def _streams(bookings: int, agencies: int) -> dict[str, Iterator[dict[str, JsonValue]]]:
    return {
        "bookings": (
            {
                "id": i,
                "product_id": f"P{i % 50}",
                "state": "A" if i % 7 else "C",
                "agency": f"C{i % agencies}",
            }
            for i in range(bookings)
        ),
        "roles": ({"booking_id": i // 2, "person_id": i} for i in range(bookings * 2)),
        "payments": ({"booking_id": i // 2, "amount": i} for i in range(bookings * 2)),
        "people": ({"id": i, "name": f"n{i}"} for i in range(bookings * 2)),
        "products": ({"id": f"P{i}", "maker_id": f"M{i % 5}"} for i in range(50)),
        "makers": ({"id": f"M{i}"} for i in range(5)),
    }


def _count(element: DocumentElement) -> int:
    return 1 + sum(_count(child) for group in element.children for child in group)


def main(bookings: int, agencies: int) -> None:
    mapping = DocumentMapping.parse(_MAPPING, columns=_COLUMNS, variables={}, timezone=None)
    started = datetime.now(UTC)
    clock = time.monotonic()
    elements = files = 0
    with (
        tempfile.TemporaryDirectory() as workdir,
        mapping.resolve(
            workdir=Path(workdir), started_at=started, required=lambda _: False
        ) as found,
    ):
        for stream, records in _streams(bookings, agencies).items():
            found.load(stream, records)
        loaded = time.monotonic()
        for file in found.files():
            files += 1
            elements += sum(_count(element) for element in file.document)
        rejected = sum(1 for _ in found.rejections())
    done = time.monotonic()
    peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss // 1024
    print(
        f"records={bookings * 7 + 55} files={files} elements={elements} rejected={rejected}"
        f" load={loaded - clock:.1f}s resolve={done - loaded:.1f}s peak={peak}MiB"
    )


if __name__ == "__main__":
    [bookings, agencies] = (int(argument) for argument in sys.argv[1:3])
    main(bookings, agencies)
