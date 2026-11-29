"""Licence names that packages write instead of an SPDX id, read as that id
before grant reads an SBOM: grant judges a name it does not know as unknown."""

from __future__ import annotations

import re
import tomllib
from collections.abc import Mapping
from pathlib import Path
from typing import cast

from .errors import StepError

WORD = re.compile(r"[^\s()]+")
SPDX_ID = re.compile(r"[A-Za-z0-9.+-]+")


def load_names(table: Path) -> dict[str, str]:
    """The names of the table, in lower case, and their SPDX id."""
    try:
        data = tomllib.loads(table.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError) as e:
        raise StepError(f"{table.name}: {e}") from e
    names: dict[str, str] = {}
    for name, spdx in data.items():
        if not isinstance(spdx, str) or not SPDX_ID.fullmatch(spdx):
            raise StepError(f"{table.name}: {name}: not an SPDX id: {spdx!r}")
        key = name.strip().lower()
        if key in names:
            raise StepError(f"{table.name}: {name}: written twice")
        names[key] = spdx
    return names


def name_in_sbom(document: object, names: Mapping[str, str]) -> object:
    """An SBOM (SPDX JSON) whose licences named in `names` (lower case name
    to SPDX id) are their SPDX id."""
    if not isinstance(document, dict):
        return document
    fields = cast("dict[str, object]", document)
    refs = _refs(fields.get("hasExtractedLicensingInfos"), names)
    named = dict(fields)
    if isinstance(packages := fields.get("packages"), list):
        named["packages"] = [_package(p, refs) for p in cast("list[object]", packages)]
    return named


def _refs(infos: object, names: Mapping[str, str]) -> dict[str, str]:
    """Each `LicenseRef-` of the SBOM whose name is in `names`, and its id."""
    refs: dict[str, str] = {}
    for info in cast("list[object]", infos) if isinstance(infos, list) else []:
        fields = cast("dict[str, object]", info) if isinstance(info, dict) else {}
        ref, name = fields.get("licenseId"), fields.get("name")
        if isinstance(ref, str) and isinstance(name, str):
            spdx = names.get(name.strip().lower())
            if spdx is not None:
                refs[ref] = spdx
    return refs


def _package(package: object, refs: Mapping[str, str]) -> object:
    if not isinstance(package, dict):
        return package
    fields = dict(cast("dict[str, object]", package))
    for key in ("licenseDeclared", "licenseConcluded"):
        if isinstance(value := fields.get(key), str):
            fields[key] = WORD.sub(lambda word: refs.get(word[0], word[0]), value)
    return fields
