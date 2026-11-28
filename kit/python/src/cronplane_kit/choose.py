"""The alternative of each SPDX `OR` the licence policy allows, chosen before
grant reads an SBOM: grant refuses an `OR` as soon as one alternative is
refused, even when the other one is allowed."""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass
from fnmatch import fnmatchcase
from pathlib import Path
from typing import cast

from .errors import StepError

TOKEN = re.compile(r"\(|\)|[^\s()]+")


@dataclass(frozen=True)
class Leaf:
    """One licence, with its exception: `Apache-2.0 WITH LLVM-exception`."""

    text: str


@dataclass(frozen=True)
class Both:
    """Licences that all apply (`AND`)."""

    parts: tuple[Node, ...]


@dataclass(frozen=True)
class Either:
    """Licences of which one is chosen (`OR`)."""

    parts: tuple[Node, ...]


Node = Leaf | Both | Either


class _Malformed(Exception):
    """Not an SPDX expression: grant judges it as it is."""


def choose(expression: str, allowed: Sequence[str]) -> str:
    """`expression` with each `OR` reduced to its first alternative that
    `allowed` (globs, as grant reads them) holds; unchanged when none is."""
    try:
        tokens = TOKEN.findall(expression)
        node, rest = _either(tokens)
    except _Malformed:
        return expression
    if rest:
        return expression
    return _text(_reduce(node, allowed))


def _either(tokens: list[str]) -> tuple[Node, list[str]]:
    node, rest = _both(tokens)
    parts = [node]
    while rest and rest[0].upper() == "OR":
        node, rest = _both(rest[1:])
        parts.append(node)
    return (parts[0] if len(parts) == 1 else Either(tuple(parts))), rest


def _both(tokens: list[str]) -> tuple[Node, list[str]]:
    node, rest = _one(tokens)
    parts = [node]
    while rest and rest[0].upper() == "AND":
        node, rest = _one(rest[1:])
        parts.append(node)
    return (parts[0] if len(parts) == 1 else Both(tuple(parts))), rest


def _one(tokens: list[str]) -> tuple[Node, list[str]]:
    match tokens:
        case ["(", *rest]:
            node, after = _either(rest)
            if not after or after[0] != ")":
                raise _Malformed
            return node, after[1:]
        case [name, word, exception, *rest] if word.upper() == "WITH" and _is_name(exception):
            if not _is_name(name):
                raise _Malformed
            return Leaf(f"{name} {word} {exception}"), rest
        case [name, *rest] if _is_name(name):
            return Leaf(name), rest
        case _:
            raise _Malformed


def _is_name(token: str) -> bool:
    return token not in ("(", ")") and token.upper() not in ("AND", "OR", "WITH")


def _holds(node: Node, allowed: Sequence[str]) -> bool:
    if isinstance(node, Leaf):
        return any(fnmatchcase(node.text.lower(), glob.lower()) for glob in allowed)
    if isinstance(node, Both):
        return all(_holds(part, allowed) for part in node.parts)
    return any(_holds(part, allowed) for part in node.parts)


def _reduce(node: Node, allowed: Sequence[str]) -> Node:
    if isinstance(node, Leaf):
        return node
    if isinstance(node, Both):
        return Both(tuple(_reduce(part, allowed) for part in node.parts))
    first = next((part for part in node.parts if _holds(part, allowed)), None)
    return node if first is None else _reduce(first, allowed)


def _text(node: Node) -> str:
    if isinstance(node, Leaf):
        return node.text
    if isinstance(node, Both):
        return " AND ".join(
            f"({_text(p)})" if isinstance(p, Either) else _text(p) for p in node.parts
        )
    return " OR ".join(f"({_text(p)})" if isinstance(p, Both) else _text(p) for p in node.parts)


def allowed_licences(policy: Path) -> list[str]:
    """The `allow:` list of grant's configuration (`licences/grant.yaml`): a
    list of plain or quoted items, one per line, as the kit writes it."""
    try:
        lines = policy.read_text(encoding="utf-8").splitlines()
    except OSError as e:
        raise StepError(f"{policy.name}: {e}") from e
    allowed: list[str] = []
    listing = False
    for line in lines:
        item = line.strip()
        if not line.startswith((" ", "-")):
            listing = line.startswith("allow:")
        elif listing and item.startswith("- "):
            allowed.append(item.removeprefix("- ").strip().strip('"'))
    return allowed


def choose_in_sbom(document: object, allowed: Sequence[str]) -> object:
    """An SBOM (SPDX or CycloneDX JSON) whose licence expressions are chosen:
    `licenseDeclared` and `licenseConcluded` of SPDX packages, `expression`
    of CycloneDX components."""
    if not isinstance(document, dict):
        return document
    fields = cast("dict[str, object]", document)
    chosen = dict(fields)
    if isinstance(packages := fields.get("packages"), list):
        chosen["packages"] = [_spdx_package(p, allowed) for p in cast("list[object]", packages)]
    if isinstance(components := fields.get("components"), list):
        chosen["components"] = [_component(c, allowed) for c in cast("list[object]", components)]
    return chosen


def _spdx_package(package: object, allowed: Sequence[str]) -> object:
    if not isinstance(package, dict):
        return package
    fields = dict(cast("dict[str, object]", package))
    for key in ("licenseDeclared", "licenseConcluded"):
        if isinstance(value := fields.get(key), str):
            fields[key] = choose(value, allowed)
    return fields


def _component(component: object, allowed: Sequence[str]) -> object:
    if not isinstance(component, dict):
        return component
    fields = dict(cast("dict[str, object]", component))
    licenses = fields.get("licenses")
    if isinstance(licenses, list):
        fields["licenses"] = [_licence(entry, allowed) for entry in cast("list[object]", licenses)]
    return fields


def _licence(entry: object, allowed: Sequence[str]) -> object:
    if not isinstance(entry, dict):
        return entry
    fields = dict(cast("dict[str, object]", entry))
    if isinstance(expression := fields.get("expression"), str):
        fields["expression"] = choose(expression, allowed)
    return fields
