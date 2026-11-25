"""The SBOM of the compiled libraries: published with the version, read by Grype and grant."""

from __future__ import annotations

from cronplane_kit.natives import Identification, Identity, Inventory, Library, Package
from cronplane_kit.natives_sbom import cyclonedx, licence_sbom

PSYCOPG = Package("psycopg-binary", "3.3.9", "LGPL-3.0-only")
OPENSSL = Identity(
    "openssl",
    "3.5.9",
    Identification.PATTERN,
    cpe="cpe:2.3:a:openssl:openssl:3.5.9:*:*:*:*:*:*:*",
    licence="Apache-2.0",
)
FOUND = Inventory(
    [
        Library(OPENSSL, PSYCOPG, ("psycopg_binary.libs/libcrypto-3a0647ea.so.3",), loaded=True),
        Library(
            Identity("libpq", "5.18", Identification.FILE_NAME),
            PSYCOPG,
            ("psycopg_binary.libs/libpq-e9b5c9ac.so.5.18",),
        ),
        Library(Identity("libcustom.so", None, Identification.NONE), None, ("x/libcustom.so",)),
    ],
    ["/lib/x86_64-linux-gnu/libc.so.6"],
)


def test_each_library_is_a_component_with_what_is_known_of_it() -> None:
    document = cyclonedx(FOUND)
    assert (document["bomFormat"], document["specVersion"]) == ("CycloneDX", "1.6")
    assert document["components"] == [
        {
            "type": "library",
            "bom-ref": "native-1",
            "name": "openssl",
            "version": "3.5.9",
            "cpe": "cpe:2.3:a:openssl:openssl:3.5.9:*:*:*:*:*:*:*",
            "licenses": [{"license": {"id": "Apache-2.0"}}],
            "properties": [
                {"name": "cronplane:identification", "value": "pattern"},
                {"name": "cronplane:loaded", "value": "true"},
                {"name": "cronplane:package", "value": "psycopg-binary@3.3.9"},
                {"name": "cronplane:package-licence", "value": "LGPL-3.0-only"},
                {"name": "cronplane:path", "value": "psycopg_binary.libs/libcrypto-3a0647ea.so.3"},
            ],
        },
        {
            "type": "library",
            "bom-ref": "native-2",
            "name": "libpq",
            "version": "5.18",
            "properties": [
                {"name": "cronplane:identification", "value": "file name"},
                {"name": "cronplane:loaded", "value": "false"},
                {"name": "cronplane:package", "value": "psycopg-binary@3.3.9"},
                {"name": "cronplane:package-licence", "value": "LGPL-3.0-only"},
                {"name": "cronplane:path", "value": "psycopg_binary.libs/libpq-e9b5c9ac.so.5.18"},
            ],
        },
        {
            "type": "library",
            "bom-ref": "native-3",
            "name": "libcustom.so",
            "properties": [
                {"name": "cronplane:identification", "value": "none"},
                {"name": "cronplane:loaded", "value": "false"},
                {"name": "cronplane:path", "value": "x/libcustom.so"},
            ],
        },
    ]
    assert document["metadata"] == {
        "properties": [{"name": "cronplane:outside", "value": "/lib/x86_64-linux-gnu/libc.so.6"}]
    }


def test_the_sbom_is_the_first_version_of_its_document() -> None:
    assert cyclonedx(FOUND)["version"] == 1


def test_a_licence_expression_stays_an_expression() -> None:
    either = Identity("lib", "1.0", Identification.SBOM, licence="Apache-2.0 OR MIT")
    [component] = cyclonedx(Inventory([Library(either, None, ())], []))["components"]
    assert component.get("licenses") == [{"expression": "Apache-2.0 OR MIT"}]


def test_grant_checks_only_the_libraries_whose_licence_is_known() -> None:
    assert [c["name"] for c in licence_sbom(FOUND)["components"]] == ["openssl"]


def test_the_purl_a_package_sbom_gives_reaches_grype() -> None:
    crate = Identity("asn1", "0.25.1", Identification.SBOM, purl="pkg:cargo/asn1@0.25.1")
    [component] = cyclonedx(Inventory([Library(crate, None, ())], []))["components"]
    assert component.get("purl") == "pkg:cargo/asn1@0.25.1"


def test_the_licence_sbom_numbers_its_components_as_the_whole_one() -> None:
    assert [c["bom-ref"] for c in licence_sbom(FOUND)["components"]] == ["native-1"]
