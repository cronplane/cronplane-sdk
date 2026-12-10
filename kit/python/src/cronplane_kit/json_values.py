"""The objects and arrays of a document read by `json.loads` or `tomllib`."""

from typing import cast


def as_object(value: object) -> dict[str, object] | None:
    """`value` when it is an object, else `None`."""
    if not isinstance(value, dict):
        return None
    # json.loads and tomllib build objects with string keys only.
    return cast("dict[str, object]", value)


def as_array(value: object) -> list[object]:
    """`value` when it is an array, else an empty one."""
    # isinstance proves a list; its items stay values to check.
    return cast("list[object]", value) if isinstance(value, list) else []
