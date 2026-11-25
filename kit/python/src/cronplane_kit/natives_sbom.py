"""The SBOM (CycloneDX) of the compiled libraries of an action: published with
the version, read by Grype for the CVEs and by grant for the licences."""

from __future__ import annotations

from typing import Required, TypedDict

from .natives import Identification, Inventory, Library


class Property(TypedDict):
    name: str
    value: str


Component = TypedDict(
    "Component",
    {
        "type": Required[str],
        "bom-ref": Required[str],
        "name": Required[str],
        "version": str,
        "cpe": str,
        "purl": str,
        "licenses": list[dict[str, object]],
        "properties": list[Property],
    },
    total=False,
)


class Metadata(TypedDict):
    properties: list[Property]


class Document(TypedDict):
    bomFormat: str
    specVersion: str
    version: int
    metadata: Metadata
    components: list[Component]


def cyclonedx(found: Inventory) -> Document:
    """Every library, with what is known of it; a CPE only with a whole
    version, so that Grype never guesses from a partial one."""
    return _document([_component(n, lib) for n, lib in enumerate(found.libraries, 1)], found)


def licence_sbom(found: Inventory) -> Document:
    """The libraries whose licence is known: grant checks those; the card
    shows the others with the licence their package declares."""
    known = [_component(n, lib) for n, lib in enumerate(found.libraries, 1) if lib.identity.licence]
    return _document(known, found)


def _document(components: list[Component], found: Inventory) -> Document:
    return {
        "bomFormat": "CycloneDX",
        "specVersion": "1.6",
        "version": 1,
        "metadata": {
            "properties": [{"name": "cronplane:outside", "value": path} for path in found.outside]
        },
        "components": components,
    }


def _component(number: int, library: Library) -> Component:
    identity = library.identity
    component: Component = {"type": "library", "bom-ref": f"native-{number}", "name": identity.name}
    if identity.version is not None:
        component["version"] = identity.version
    if identity.cpe is not None and identity.identification is not Identification.FILE_NAME:
        component["cpe"] = identity.cpe
    if identity.purl is not None:
        component["purl"] = identity.purl
    if identity.licence is not None:
        spdx = identity.licence
        component["licenses"] = (
            [{"expression": spdx}] if " " in spdx else [{"license": {"id": spdx}}]
        )
    properties: list[Property] = [
        {"name": "cronplane:identification", "value": identity.identification.value},
        {"name": "cronplane:loaded", "value": "true" if library.loaded else "false"},
    ]
    if library.package is not None:
        package = library.package
        properties.append(
            {"name": "cronplane:package", "value": f"{package.name}@{package.version}"}
        )
        if package.licence is not None:
            properties.append({"name": "cronplane:package-licence", "value": package.licence})
    properties.extend({"name": "cronplane:path", "value": path} for path in library.paths)
    component["properties"] = properties
    return component
