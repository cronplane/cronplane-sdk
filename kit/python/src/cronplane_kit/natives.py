"""The compiled libraries an action ships or loads, and what is known of each:
its version, its CPE (for Grype) and its licence."""

from __future__ import annotations

import json
import os
import re
import tomllib
from dataclasses import dataclass, replace
from email.parser import HeaderParser
from enum import StrEnum
from pathlib import Path
from typing import cast

from .errors import StepError

#: The first bytes of a compiled library (ELF).
ELF = b"\x7fELF"
#: A library the dynamic loader starts (glibc, `LD_DEBUG=libs`).
LOADED = re.compile(r"calling init: (\S+)")
#: A module of the package itself (Python extension, Node.js addon): its
#: code is the package's, which the audit and the licences step check.
PACKAGE_MODULE = re.compile(r"\.(?:cpython-[^.]+|pypy[^.]*|abi3)\.so$|\.node$")
#: A shipped library with its version in its name; auditwheel adds a hash:
#: `libpq-e9b5c9ac.so.5.18`.
VERSIONED_FILE = re.compile(
    r"^(?P<name>[\w+.-]+?)(?:-[0-9a-f]{8})?\.so\.(?P<version>\d+(?:\.\d+)*)$"
)


class Identification(StrEnum):
    """How the version of a library is known."""

    #: The SBOM the package ships (PEP 770).
    SBOM = "sbom"
    #: A pattern of the kit's table, read in the binary.
    PATTERN = "pattern"
    #: The version in the file name only: partial, its CVEs are not checked.
    FILE_NAME = "file name"
    #: Nothing: neither its version nor its licence is known.
    NONE = "none"


@dataclass(frozen=True)
class Identity:
    """What is known of one compiled library."""

    name: str
    version: str | None
    identification: Identification
    #: Only with a whole version: Grype finds the CVEs by it.
    cpe: str | None = None
    #: An SPDX expression, only when it is known for sure.
    licence: str | None = None
    #: Its package URL, as the package's own SBOM gives it (`pkg:cargo/…`).
    purl: str | None = None


@dataclass(frozen=True)
class Package:
    """The installed package that ships a library."""

    name: str
    version: str
    #: The licence it declares; it stands for a library whose own is unknown.
    licence: str | None


@dataclass(frozen=True)
class Library:
    """A compiled library of an environment: what is known of it, the package
    that ships it and its files (relative to the folder of the packages)."""

    identity: Identity
    package: Package | None
    paths: tuple[str, ...]
    #: The tests loaded it.
    loaded: bool = False


@dataclass(frozen=True)
class Inventory:
    """The compiled libraries of an action."""

    #: Those its packages ship.
    libraries: list[Library]
    #: Those the tests loaded from out of every package: the system's, or the
    #: image's in a container (identified from the image's own packages).
    outside: list[str]


@dataclass(frozen=True)
class Rule:
    """A line of the table of known libraries."""

    name: str
    pattern: re.Pattern[bytes]
    example: str
    example_version: str
    #: `vendor:product` of its CPE.
    cpe: str | None = None
    #: Its licence from each version on, the newest first: `((3,), "Apache-2.0")`.
    licences: tuple[tuple[tuple[int, ...], str], ...] = ()

    def identity(self, version: str) -> Identity:
        cpe = f"cpe:2.3:a:{self.cpe}:{version}:*:*:*:*:*:*:*" if self.cpe else None
        numbers = _numbers(version)
        licence = next((spdx for since, spdx in self.licences if numbers >= since), None)
        return Identity(self.name, version, Identification.PATTERN, cpe=cpe, licence=licence)

    def version_in(self, data: bytes) -> str | None:
        """The version the pattern reads in `data`, if it is there."""
        found = self.pattern.search(data)
        return found.group(1).decode("ascii") if found else None


@dataclass(frozen=True)
class Line:
    """A line of the table, as read: its fields are checked one by one."""

    table: str
    name: str
    fields: dict[str, object]

    def optional_text(self, key: str) -> str | None:
        found = self.fields.get(key)
        if found is not None and not isinstance(found, str):
            raise StepError(f"{self.table}: {self.name}: {key} is not text")
        return found

    def licences(self) -> tuple[tuple[tuple[int, ...], str], ...]:
        found = self.fields.get("licences", {})
        if not isinstance(found, dict):
            raise StepError(f"{self.table}: {self.name}: licences is not a table")
        pairs: list[tuple[tuple[int, ...], str]] = []
        for since, spdx in cast("dict[str, object]", found).items():
            if not isinstance(spdx, str):
                raise StepError(f"{self.table}: {self.name}: the licence from {since} is not text")
            pairs.append((_numbers(since), spdx))
        return tuple(sorted(pairs, reverse=True))

    def text(self, key: str) -> str:
        found = self.fields.get(key)
        if not isinstance(found, str):
            raise StepError(f"{self.table}: {self.name} has no {key}")
        return found


def load_rules(table: Path) -> list[Rule]:
    """The rules of the table, in its order."""
    try:
        data = tomllib.loads(table.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError) as e:
        raise StepError(f"{table.name}: {e}") from e
    rules: list[Rule] = []
    for name, value in data.items():
        line = Line(
            table.name, name, cast("dict[str, object]", value) if isinstance(value, dict) else {}
        )
        rules.append(
            Rule(
                name,
                re.compile(line.text("pattern").encode()),
                line.text("example"),
                line.text("example_version"),
                line.optional_text("cpe"),
                line.licences(),
            )
        )
    return rules


def identify(data: bytes, file_name: str, rules: list[Rule]) -> Identity | None:
    """What is known of the compiled library `data`; `None` when it is not one."""
    if not data.startswith(ELF):
        return None
    for rule in rules:
        version = rule.version_in(data)
        if version is not None:
            return rule.identity(version)
    if PACKAGE_MODULE.search(file_name):
        return None
    named = VERSIONED_FILE.match(file_name)
    if named:
        return Identity(named["name"], named["version"], Identification.FILE_NAME)
    return Identity(file_name, None, Identification.NONE)


def _numbers(version: str) -> tuple[int, ...]:
    """The leading numbers of a version, for an order: `1.1.1k` is `(1, 1, 1)`."""
    numbers: list[int] = []
    for part in version.split("."):
        digits = re.match(r"\d+", part)
        if digits is None:
            break
        numbers.append(int(digits.group()))
    return tuple(numbers)


def shipped(environment: Path, rules: list[Rule]) -> list[Library]:
    """The compiled libraries the packages of `environment` ship: what their
    own SBOM declares (PEP 770), then what the files show."""
    found = _Found()
    for packages in sorted(environment.rglob("site-packages")):
        owners, declared = _python_packages(packages)
        for package, identity in declared:
            found.add(package, identity, None)
        for path in sorted(p for p in packages.rglob("*") if p.is_file()):
            relative = path.relative_to(packages).as_posix()
            identity = _identify_file(path, rules)
            if identity is not None:
                found.add(owners.get(relative), identity, relative)
    for modules in _top_node_modules(environment):
        npm_owners: dict[Path, Package | None] = {}
        for path in sorted(p for p in modules.rglob("*") if p.is_file()):
            identity = _identify_file(path, rules)
            if identity is not None:
                relative = path.relative_to(modules).as_posix()
                found.add(_npm_owner(modules, relative, npm_owners), identity, relative)
    return found.libraries()


def _top_node_modules(environment: Path) -> list[Path]:
    """The `node_modules` folders of `environment` that are not in another one."""
    return [
        folder
        for folder in sorted(environment.rglob("node_modules"))
        if "node_modules" not in folder.relative_to(environment).parts[:-1]
    ]


def _npm_owner(modules: Path, relative: str, known: dict[Path, Package | None]) -> Package | None:
    """The npm package a file of `modules` is in: the one of the last
    `node_modules/` of its path (`@scope/name` or `name`)."""
    prefix, marker, inner = relative.rpartition("node_modules/")
    parts = inner.split("/")
    name_parts = parts[:2] if inner.startswith("@") else parts[:1]
    folder = modules / f"{prefix}{marker}" / "/".join(name_parts)
    if folder not in known:
        known[folder] = _npm_package(folder / "package.json")
    return known[folder]


def _npm_package(manifest: Path) -> Package | None:
    try:
        data: object = json.loads(manifest.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    fields = cast("dict[str, object]", data) if isinstance(data, dict) else {}
    name, version, licence = fields.get("name"), fields.get("version"), fields.get("license")
    if not isinstance(name, str) or not isinstance(version, str):
        return None
    return Package(name, version, licence if isinstance(licence, str) else None)


class _Found:
    """The libraries found so far: one per package, name and version. What
    is found first wins; what it lacks (a CPE, a licence) is taken later."""

    def __init__(self) -> None:
        self._by_key: dict[tuple[Package | None, str, str | None], tuple[Identity, list[str]]] = {}

    def add(self, package: Package | None, identity: Identity, path: str | None) -> None:
        key = (package, identity.name, identity.version)
        known = self._by_key.get(key)
        paths: list[str] = []
        if known is not None:
            first, paths = known
            identity = replace(
                first, cpe=first.cpe or identity.cpe, licence=first.licence or identity.licence
            )
        paths.extend([path] if path else [])
        self._by_key[key] = (identity, paths)

    def libraries(self) -> list[Library]:
        return [
            Library(identity, package, tuple(paths))
            for (package, _name, _version), (identity, paths) in self._by_key.items()
        ]


def _identify_file(path: Path, rules: list[Rule]) -> Identity | None:
    try:
        with path.open("rb") as file:
            if file.read(len(ELF)) != ELF:
                return None
        return identify(path.read_bytes(), path.name, rules)
    except OSError as e:
        raise StepError(f"{path}: {e}") from e


def _python_packages(packages: Path) -> tuple[dict[str, Package], list[tuple[Package, Identity]]]:
    """The package that installed each file of `packages` (by its RECORD),
    and the libraries each package declares in its own SBOM."""
    owners: dict[str, Package] = {}
    declared: list[tuple[Package, Identity]] = []
    for info in sorted(packages.glob("*.dist-info")):
        try:
            metadata = HeaderParser().parsestr((info / "METADATA").read_text(encoding="utf-8"))
            record = (info / "RECORD").read_text(encoding="utf-8")
        except OSError:
            continue
        name, version = metadata.get("Name"), metadata.get("Version")
        if name is None or version is None:
            continue
        licence = metadata.get("License-Expression") or metadata.get("License")
        package = Package(name, version, licence)
        for line in record.splitlines():
            path = line.split(",", 1)[0]
            if path:
                owners[path] = package
        for document in sorted((info / "sboms").glob("*.json")):
            declared.extend((package, identity) for identity in _declared(document))
    return owners, declared


def _declared(document: Path) -> list[Identity]:
    """The libraries a CycloneDX SBOM of a package declares, but the Python
    packages it names (the package itself); an unreadable SBOM declares
    nothing: it is only a hint."""
    try:
        data: object = json.loads(document.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    components = (
        cast("dict[str, object]", data).get("components") if isinstance(data, dict) else None
    )
    if not isinstance(components, list):
        return []
    found: list[Identity] = []
    for component in cast("list[object]", components):
        fields = cast("dict[str, object]", component) if isinstance(component, dict) else {}
        name, version, purl = fields.get("name"), fields.get("version"), fields.get("purl")
        if not isinstance(name, str) or not isinstance(version, str):
            continue
        if isinstance(purl, str) and purl.startswith("pkg:pypi/"):
            continue
        cpe = fields.get("cpe")
        found.append(
            Identity(
                name.lower(),
                version,
                Identification.SBOM,
                cpe=cpe if isinstance(cpe, str) else None,
                licence=_spdx(fields.get("licenses")),
                purl=purl if isinstance(purl, str) else None,
            )
        )
    return found


def _spdx(licenses: object) -> str | None:
    """The SPDX licence of a CycloneDX component: an id or an expression."""
    for entry in cast("list[object]", licenses) if isinstance(licenses, list) else []:
        fields = cast("dict[str, object]", entry) if isinstance(entry, dict) else {}
        expression = fields.get("expression")
        if isinstance(expression, str):
            return expression
        licence = fields.get("license")
        spdx = cast("dict[str, object]", licence).get("id") if isinstance(licence, dict) else None
        if isinstance(spdx, str):
            return spdx
    return None


def loaded_paths(traces: Path) -> list[str]:
    """The libraries the processes of `traces` loaded, each once, sorted:
    `traces` holds the files of `LD_DEBUG=libs` (`LD_DEBUG_OUTPUT`)."""
    loaded: set[str] = set()
    try:
        for trace in traces.iterdir():
            for found in LOADED.finditer(trace.read_text(encoding="utf-8", errors="replace")):
                loaded.add(os.path.normpath(found.group(1)))
    except OSError as e:
        raise StepError(f"traces: {e}") from e
    return sorted(loaded)


def inventory(environment: Path, rules: list[Rule], loaded: list[str]) -> Inventory:
    """The libraries the packages of `environment` ship, each marked when it
    is in `loaded`, with what `loaded` holds out of every package. A library
    of a package the action does not run with (a test tool) is left out."""
    libraries = shipped(environment, rules)
    owners = _LoadedOwners()
    in_packages: set[tuple[str, str]] = set()
    outside: list[str] = []
    for path in loaded:
        owned = owners.of(path)
        if owned is None:
            outside.append(path)
        else:
            in_packages.add(owned)
    marked = [
        replace(lib, loaded=True)
        if lib.package and any((lib.package.name, p) in in_packages for p in lib.paths)
        else lib
        for lib in libraries
    ]
    return Inventory(marked, outside)


class _LoadedOwners:
    """The package of a loaded library, from the folder of packages it was
    loaded from (the tests' own, with their development packages)."""

    def __init__(self) -> None:
        self._python: dict[str, dict[str, Package]] = {}
        self._npm: dict[Path, Package | None] = {}

    def of(self, path: str) -> tuple[str, str] | None:
        """The name of its package and its path in the folder of packages."""
        root, marker, relative = path.rpartition("/site-packages/")
        if marker:
            folder = f"{root}{marker}"
            if folder not in self._python:
                self._python[folder] = _python_packages(Path(folder))[0]
            owner = self._python[folder].get(relative)
            return (owner.name, relative) if owner else None
        root, marker, relative = path.partition("/node_modules/")
        if marker:
            owner = _npm_owner(Path(f"{root}{marker}"), relative, self._npm)
            return (owner.name, relative) if owner else None
        return None
