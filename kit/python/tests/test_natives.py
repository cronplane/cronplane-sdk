"""The compiled libraries an action ships or loads, and what is known of each."""

from __future__ import annotations

import json
import re
from dataclasses import replace
from pathlib import Path

import pytest

from cronplane_kit.cli import KIT, main
from cronplane_kit.errors import StepError
from cronplane_kit.natives import (
    Identification,
    Identity,
    Library,
    Package,
    Rule,
    identify,
    inventory,
    load_rules,
    loaded_paths,
    shipped,
)

RULES = load_rules(KIT / "natives" / "libraries.toml")


@pytest.mark.parametrize("rule", RULES, ids=lambda r: r.name)
def test_each_rule_reads_the_version_of_its_example(rule: Rule) -> None:
    assert rule.version_in(rule.example.encode()) == rule.example_version


@pytest.mark.parametrize("missing", ["pattern", "example", "example_version"])
def test_a_rule_without_its_pattern_or_example_is_refused(tmp_path: Path, missing: str) -> None:
    fields = {"pattern": "v(1)", "example": "v1", "example_version": "1"}
    del fields[missing]
    table = tmp_path / "libraries.toml"
    table.write_text("lib = { " + ", ".join(f'{k} = "{v}"' for k, v in fields.items()) + " }\n")
    with pytest.raises(StepError, match=f"libraries.toml: lib has no {missing}"):
        load_rules(table)


def elf(*texts: str) -> bytes:
    """The bytes of a compiled library holding `texts`."""
    return b"\x7fELF\x02\x01\x01" + b"\x00" * 9 + b"\x00".join(t.encode() for t in texts)


@pytest.mark.parametrize(
    ("text", "version", "licence"),
    [
        ("OpenSSL 3.5.9 29 Sep 2026", "3.5.9", "Apache-2.0"),
        ("OpenSSL 1.1.1k  25 Mar 2021", "1.1.1k", "OpenSSL"),
    ],
)
def test_a_known_library_gives_its_version_cpe_and_licence(
    text: str, version: str, licence: str
) -> None:
    found = identify(elf("GCC: (GNU) 10.2.1", text), "libcrypto-3a0647ea.so.3", RULES)
    assert found == Identity(
        "openssl",
        version,
        Identification.PATTERN,
        cpe=f"cpe:2.3:a:openssl:openssl:{version}:*:*:*:*:*:*:*",
        licence=licence,
    )


@pytest.mark.parametrize(
    ("extra", "message"),
    [
        ("cpe = 3", "lib: cpe is not text"),
        ('licences = "MIT"', "lib: licences is not a table"),
        ('licences = { "3" = 1 }', "lib: the licence from 3 is not text"),
    ],
)
def test_a_rule_with_a_wrong_cpe_or_licence_is_refused(
    tmp_path: Path, extra: str, message: str
) -> None:
    table = tmp_path / "libraries.toml"
    table.write_text(
        f'lib = {{ pattern = "v(1)", example = "v1", example_version = "1", {extra} }}\n'
    )
    with pytest.raises(StepError, match=message):
        load_rules(table)


def test_a_file_that_is_not_a_compiled_library_is_ignored() -> None:
    assert identify(b"OpenSSL 3.5.9 29 Sep 2026", "README.so.3", RULES) is None


@pytest.mark.parametrize(
    ("file_name", "name", "version"),
    [
        ("libpq-e9b5c9ac.so.5.18", "libpq", "5.18"),
        ("libssl-6a9b88ec.so.3", "libssl", "3"),
        ("libkeyutils.so.1.5", "libkeyutils", "1.5"),
    ],
)
def test_an_unknown_library_gives_the_version_of_its_file_name_only(
    file_name: str, name: str, version: str
) -> None:
    assert identify(elf("GCC: (GNU) 10.2.1"), file_name, RULES) == Identity(
        name, version, Identification.FILE_NAME
    )


@pytest.mark.parametrize("file_name", ["libcustom.so", "libldap-fb847fea.so"])
def test_an_unknown_library_without_a_version_is_unidentified(file_name: str) -> None:
    assert identify(elf("GCC: (GNU) 10.2.1"), file_name, RULES) == Identity(
        file_name, None, Identification.NONE
    )


@pytest.mark.parametrize(
    "file_name",
    [
        "_psycopg.cpython-312-x86_64-linux-gnu.so",
        "_rust.abi3.so",
        "addon.node",
        "x.pypy310-pp73-x86_64-linux-gnu.so",
    ],
)
def test_a_module_of_the_package_itself_is_not_a_library_it_ships(file_name: str) -> None:
    assert identify(elf("GCC: (GNU) 10.2.1"), file_name, RULES) is None


def test_a_module_of_the_package_that_holds_a_known_library_ships_it() -> None:
    found = identify(elf("OpenSSL 4.1.1 1 Dec 2026"), "_rust.abi3.so", RULES)
    assert found is not None
    assert (found.name, found.version) == ("openssl", "4.1.1")


def site(tmp_path: Path) -> Path:
    """The site-packages of an installed environment."""
    folder = tmp_path / "env" / "lib" / "python3.12" / "site-packages"
    folder.mkdir(parents=True)
    return folder


def install(
    site: Path, name: str, version: str, files: dict[str, bytes], metadata: str = ""
) -> Path:
    """A package as uv installs it: its files, its METADATA and its RECORD."""
    info = site / f"{name.replace('-', '_')}-{version}.dist-info"
    info.mkdir()
    (info / "METADATA").write_text(
        f"Metadata-Version: 2.4\nName: {name}\nVersion: {version}\n{metadata}"
    )
    for path, data in files.items():
        (site / path).parent.mkdir(parents=True, exist_ok=True)
        (site / path).write_bytes(data)
    record = [f"{path},sha256=x,{len(data)}" for path, data in files.items()]
    (info / "RECORD").write_text("\n".join([*record, f"{info.name}/METADATA,,"]) + "\n")
    return info


PSYCOPG = Package("psycopg-binary", "3.3.9", "LGPL-3.0-only")


def test_a_shipped_library_belongs_to_the_package_that_installs_it(tmp_path: Path) -> None:
    packages = site(tmp_path)
    install(
        packages,
        "psycopg-binary",
        "3.3.9",
        {
            "psycopg_binary/__init__.py": b"",
            "psycopg_binary/_psycopg.cpython-312-x86_64-linux-gnu.so": elf(),
            "psycopg_binary.libs/libcrypto-3a0647ea.so.3": elf("OpenSSL 3.5.9 29 Sep 2026"),
            "psycopg_binary.libs/libpq-e9b5c9ac.so.5.18": elf(),
        },
        "License-Expression: LGPL-3.0-only\n",
    )
    assert shipped(tmp_path / "env", RULES) == [
        Library(
            RULES[0].identity("3.5.9"), PSYCOPG, ("psycopg_binary.libs/libcrypto-3a0647ea.so.3",)
        ),
        Library(
            Identity("libpq", "5.18", Identification.FILE_NAME),
            PSYCOPG,
            ("psycopg_binary.libs/libpq-e9b5c9ac.so.5.18",),
        ),
    ]


@pytest.mark.parametrize(
    ("metadata", "licence"),
    [
        ("License-Expression: MIT\nLicense: BSD\n", "MIT"),
        ("License: BSD 3-Clause\n", "BSD 3-Clause"),
        ("", None),
    ],
)
def test_the_package_gives_the_licence_it_declares(
    tmp_path: Path, metadata: str, licence: str | None
) -> None:
    install(site(tmp_path), "lib", "1.0", {"lib/libx.so.1": elf()}, metadata)
    [library] = shipped(tmp_path / "env", RULES)
    assert library.package == Package("lib", "1.0", licence)


def test_a_library_no_package_installed_has_no_package(tmp_path: Path) -> None:
    packages = site(tmp_path)
    (packages / "stray").mkdir()
    (packages / "stray" / "libx.so.1").write_bytes(elf())
    [library] = shipped(tmp_path / "env", RULES)
    assert (library.package, library.paths) == (None, ("stray/libx.so.1",))


def test_a_package_without_metadata_owns_nothing(tmp_path: Path) -> None:
    packages = site(tmp_path)
    info = install(packages, "lib", "1.0", {"lib/libx.so.1": elf()})
    (info / "METADATA").unlink()
    [library] = shipped(tmp_path / "env", RULES)
    assert library.package is None


def sbom(info: Path, *components: dict[str, object]) -> None:
    """The SBOM a package ships (PEP 770)."""
    (info / "sboms").mkdir()
    document = {"bomFormat": "CycloneDX", "specVersion": "1.6", "components": list(components)}
    (info / "sboms" / "bundled.cdx.json").write_text(json.dumps(document))


CRYPTOGRAPHY = Package("cryptography", "51.0.1", "Apache-2.0 OR BSD-3-Clause")


def test_the_sbom_of_a_package_names_what_it_bundles(tmp_path: Path) -> None:
    info = install(
        site(tmp_path),
        "cryptography",
        "51.0.1",
        {"cryptography/_rust.abi3.so": elf("OpenSSL 4.1.1 1 Dec 2026")},
        "License-Expression: Apache-2.0 OR BSD-3-Clause\n",
    )
    sbom(
        info,
        {
            "type": "library",
            "name": "cryptography",
            "version": "51.0.1",
            "purl": "pkg:pypi/cryptography@51.0.1",
        },
        {
            "type": "library",
            "name": "OpenSSL",
            "version": "4.1.1",
            "licenses": [{"license": {"id": "Apache-2.0"}}],
        },
        {
            "type": "library",
            "name": "keyutils-libs",
            "version": "1.5.8",
            "licenses": [{"expression": "LGPL-2.1-or-later"}],
        },
        {"type": "library", "name": "asn1", "version": "0.25.1", "purl": "pkg:cargo/asn1@0.25.1"},
    )
    assert shipped(tmp_path / "env", RULES) == [
        Library(
            Identity(
                "openssl",
                "4.1.1",
                Identification.SBOM,
                cpe="cpe:2.3:a:openssl:openssl:4.1.1:*:*:*:*:*:*:*",
                licence="Apache-2.0",
            ),
            CRYPTOGRAPHY,
            ("cryptography/_rust.abi3.so",),
        ),
        Library(
            Identity("keyutils-libs", "1.5.8", Identification.SBOM, licence="LGPL-2.1-or-later"),
            CRYPTOGRAPHY,
            (),
        ),
        Library(
            Identity("asn1", "0.25.1", Identification.SBOM, purl="pkg:cargo/asn1@0.25.1"),
            CRYPTOGRAPHY,
            (),
        ),
    ]


@pytest.mark.parametrize(
    "content", ["{not json", '{"components": "none"}', '{"components": [3, {"name": 1}]}']
)
def test_an_unreadable_sbom_of_a_package_is_only_a_missing_hint(
    tmp_path: Path, content: str
) -> None:
    info = install(site(tmp_path), "lib", "1.0", {"lib/libx.so.1": elf()})
    (info / "sboms").mkdir()
    (info / "sboms" / "x.json").write_text(content)
    [library] = shipped(tmp_path / "env", RULES)
    assert library.identity == Identity("libx", "1", Identification.FILE_NAME)


def test_the_traces_give_each_library_loaded_once(tmp_path: Path) -> None:
    traces = tmp_path / "traces"
    traces.mkdir()
    (traces / "trace.101").write_text(
        "     101:\tfind library=libc.so.6 [0]; searching\n"
        "     101:\tcalling init: /lib/x86_64-linux-gnu/libc.so.6\n"
        "     101:\tcalling init: /env/site-packages/pkg/../pkg.libs/libpq-e9b5c9ac.so.5.18\n"
    )
    (traces / "trace.102").write_text("     102:\tcalling init: /lib/x86_64-linux-gnu/libc.so.6\n")
    assert loaded_paths(traces) == [
        "/env/site-packages/pkg.libs/libpq-e9b5c9ac.so.5.18",
        "/lib/x86_64-linux-gnu/libc.so.6",
    ]


def test_a_trace_with_a_path_that_is_not_utf_8_still_gives_its_libraries(
    tmp_path: Path,
) -> None:
    traces = tmp_path / "traces"
    traces.mkdir()
    (traces / "trace.101").write_bytes(b"     101:\tcalling init: /lib/caf\xe9/libx.so.1\n")
    assert loaded_paths(traces) == ["/lib/caf\ufffd/libx.so.1"]


def test_traces_that_cannot_be_read_say_so(tmp_path: Path) -> None:
    with pytest.raises(StepError, match="traces: "):
        loaded_paths(tmp_path / "traces")


def test_the_tests_tell_which_libraries_load_and_drop_the_dev_ones(tmp_path: Path) -> None:
    pq = {"pkg.libs/libpq-e9b5c9ac.so.5.18": elf(), "pkg.libs/libz-1a2b3c4d.so.1.3": elf()}
    install(site(tmp_path / "run"), "pkg", "1.0", pq)
    tests = site(tmp_path / "tests")
    install(tests, "pkg", "1.0", pq)
    install(tests, "pytest-thing", "2.0", {"thing.libs/libssl-0a0b0c0d.so.3": elf()})
    loaded = [
        f"{tests}/pkg.libs/libpq-e9b5c9ac.so.5.18",
        f"{tests}/thing.libs/libssl-0a0b0c0d.so.3",
        "/lib/x86_64-linux-gnu/libc.so.6",
        f"{tests}/stray/libq.so.1",
    ]
    found = inventory(tmp_path / "run" / "env", RULES, loaded)
    assert [(lib.identity.name, lib.loaded) for lib in found.libraries] == [
        ("libpq", True),
        ("libz", False),
    ]
    assert found.outside == ["/lib/x86_64-linux-gnu/libc.so.6", f"{tests}/stray/libq.so.1"]


def test_a_library_belongs_to_the_last_site_packages_of_its_path(tmp_path: Path) -> None:
    pq = {"pkg.libs/libpq-e9b5c9ac.so.5.18": elf()}
    install(site(tmp_path / "run"), "pkg", "1.0", pq)
    inner = site(tmp_path / "tests") / "tool" / "site-packages"
    inner.mkdir(parents=True)
    install(inner, "pkg", "1.0", pq)
    found = inventory(tmp_path / "run" / "env", RULES, [f"{inner}/pkg.libs/libpq-e9b5c9ac.so.5.18"])
    assert [(lib.identity.name, lib.loaded) for lib in found.libraries] == [("libpq", True)]
    assert found.outside == []


def npm(
    modules: Path, name: str, version: str, files: dict[str, bytes], licence: str = "MIT"
) -> None:
    """A package as `bun install` puts it in `node_modules`."""
    folder = modules / name
    folder.mkdir(parents=True)
    (folder / "package.json").write_text(
        json.dumps({"name": name, "version": version, "license": licence})
    )
    for path, data in files.items():
        (folder / path).parent.mkdir(parents=True, exist_ok=True)
        (folder / path).write_bytes(data)


def test_a_library_of_an_npm_package_belongs_to_it(tmp_path: Path) -> None:
    modules = tmp_path / "action" / "node_modules"
    npm(modules, "pg-native", "3.0.1", {"build/addon.node": elf(), "lib/libpq.so.5.18": elf()})
    npm(modules, "@acme/zip", "1.2.0", {"prebuilds/libz.so.1.3": elf()}, "Apache-2.0")
    npm(modules / "@acme" / "zip" / "node_modules", "inner", "0.1.0", {"libq.so.2": elf()})
    assert sorted(shipped(tmp_path / "action", RULES), key=lambda lib: lib.paths) == [
        Library(
            Identity("libq", "2", Identification.FILE_NAME),
            Package("inner", "0.1.0", "MIT"),
            ("@acme/zip/node_modules/inner/libq.so.2",),
        ),
        Library(
            Identity("libz", "1.3", Identification.FILE_NAME),
            Package("@acme/zip", "1.2.0", "Apache-2.0"),
            ("@acme/zip/prebuilds/libz.so.1.3",),
        ),
        Library(
            Identity("libpq", "5.18", Identification.FILE_NAME),
            Package("pg-native", "3.0.1", "MIT"),
            ("pg-native/lib/libpq.so.5.18",),
        ),
    ]


def test_the_tests_tell_which_npm_libraries_load(tmp_path: Path) -> None:
    files = {"lib/libpq.so.5.18": elf()}
    npm(tmp_path / "run" / "node_modules", "pg-native", "3.0.1", files)
    tests = tmp_path / "tests" / "node_modules"
    npm(tests, "pg-native", "3.0.1", files)
    npm(tests, "bench-tool", "1.0.0", {"libb.so.1": elf()})
    loaded = [f"{tests}/pg-native/lib/libpq.so.5.18", f"{tests}/bench-tool/libb.so.1"]
    found = inventory(tmp_path / "run", RULES, loaded)
    assert [(lib.identity.name, lib.loaded) for lib in found.libraries] == [("libpq", True)]
    assert found.outside == []


def test_an_npm_package_without_a_readable_manifest_owns_nothing(tmp_path: Path) -> None:
    modules = tmp_path / "action" / "node_modules"
    npm(modules, "pkg", "1.0.0", {"libx.so.1": elf()})
    (modules / "pkg" / "package.json").write_text("{broken")
    [library] = shipped(tmp_path / "action", RULES)
    assert library.package is None


def test_the_command_writes_both_sboms_and_says_what_it_found(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    packages = site(tmp_path)
    install(
        packages,
        "psycopg-binary",
        "3.3.9",
        {
            "psycopg_binary.libs/libcrypto-3a0647ea.so.3": elf("OpenSSL 3.5.9 29 Sep 2026"),
            "psycopg_binary.libs/libpq-e9b5c9ac.so.5.18": elf(),
            "psycopg_binary.libs/libldap.so": elf(),
        },
    )
    traces = tmp_path / "traces"
    traces.mkdir()
    loaded = f"{packages}/psycopg_binary.libs/libpq-e9b5c9ac.so.5.18"
    (traces / "trace.1").write_text(f"1: calling init: {loaded}\n1: calling init: /lib/libc.so.6\n")
    sbom, licences = tmp_path / "natives.cdx.json", tmp_path / "licences.cdx.json"
    with pytest.raises(SystemExit) as ended:
        main(
            [
                "natives",
                str(tmp_path / "env"),
                "--traces",
                str(traces),
                "--sbom",
                str(sbom),
                "--licences",
                str(licences),
            ]
        )
    assert ended.value.code == 0
    assert len(json.loads(sbom.read_text())["components"]) == 3
    assert len(json.loads(licences.read_text())["components"]) == 1
    assert capsys.readouterr().out == (
        "natives: 3 compiled libraries: 1 with its version, 1 with the version of its file "
        "name only (CVEs not checked), 1 unidentified; 2 with a licence not checked; "
        "1 loaded by the tests; 1 loaded from out of the packages\n"
    )


def test_the_command_says_why_it_cannot_read_the_traces(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    site(tmp_path)
    with pytest.raises(SystemExit) as ended:
        main(
            [
                "natives",
                str(tmp_path / "env"),
                "--traces",
                str(tmp_path / "none"),
                "--sbom",
                str(tmp_path / "a.json"),
                "--licences",
                str(tmp_path / "b.json"),
            ]
        )
    assert ended.value.code == 1
    assert capsys.readouterr().err.startswith("✗ natives: traces: ")


@pytest.mark.parametrize("content", [None, "lib = {"])
def test_a_table_that_cannot_be_read_says_why(tmp_path: Path, content: str | None) -> None:
    table = tmp_path / "libraries.toml"
    if content is not None:
        table.write_text(content)
    with pytest.raises(StepError, match=r"libraries\.toml: "):
        load_rules(table)


def test_the_licence_by_version_reads_the_leading_numbers_only() -> None:
    [openssl] = [rule for rule in RULES if rule.name == "openssl"]
    assert openssl.identity("3.beta").licence == "Apache-2.0"
    assert openssl.identity("1.0.2zk").licence == "OpenSSL"


def test_an_npm_package_with_two_libraries_owns_both(tmp_path: Path) -> None:
    npm(
        tmp_path / "action" / "node_modules",
        "pkg",
        "1.0.0",
        {"liba.so.1": elf(), "libb.so.2": elf()},
    )
    assert {lib.package for lib in shipped(tmp_path / "action", RULES)} == {
        Package("pkg", "1.0.0", "MIT")
    }


def test_an_npm_manifest_without_a_version_owns_nothing(tmp_path: Path) -> None:
    modules = tmp_path / "action" / "node_modules"
    npm(modules, "pkg", "1.0.0", {"libx.so.1": elf()})
    (modules / "pkg" / "package.json").write_text('{"name": "pkg"}')
    [library] = shipped(tmp_path / "action", RULES)
    assert library.package is None


def test_a_library_that_cannot_be_read_says_why(tmp_path: Path) -> None:
    packages = site(tmp_path)
    install(packages, "lib", "1.0", {"lib/libx.so.1": elf()})
    (packages / "lib" / "libx.so.1").chmod(0)
    try:
        with pytest.raises(StepError, match=r"libx\.so\.1: "):
            shipped(tmp_path / "env", RULES)
    finally:
        (packages / "lib" / "libx.so.1").chmod(0o644)


def test_metadata_without_a_name_and_a_record_with_a_blank_line_own_nothing_more(
    tmp_path: Path,
) -> None:
    packages = site(tmp_path)
    nameless = install(packages, "a", "1.0", {"a/liba.so.1": elf()})
    (nameless / "METADATA").write_text("Metadata-Version: 2.4\nVersion: 1.0\n")
    named = install(packages, "b", "1.0", {"b/libb.so.1": elf()})
    (named / "RECORD").write_text("\nb/libb.so.1,,\n")
    owners = {lib.paths: lib.package for lib in shipped(tmp_path / "env", RULES)}
    assert owners == {("a/liba.so.1",): None, ("b/libb.so.1",): Package("b", "1.0", None)}


@pytest.mark.parametrize(
    ("licenses", "licence"),
    [
        ([{"license": {"name": "Some licence"}}, {"license": {"id": "MIT"}}], "MIT"),
        ([{"license": {"name": "Some licence"}}, "x"], None),
        ("MIT", None),
    ],
)
def test_a_bundled_component_gives_an_spdx_licence_only(
    tmp_path: Path, licenses: object, licence: str | None
) -> None:
    info = install(site(tmp_path), "lib", "1.0", {})
    sbom(info, {"name": "zlib", "version": "1.3.1", "licenses": licenses})
    [library] = shipped(tmp_path / "env", RULES)
    assert library.identity.licence == licence


def test_a_rule_without_cpe_nor_licence_gives_neither() -> None:
    [krb5] = [rule for rule in RULES if rule.name == "krb5"]
    assert krb5.identity("1.22.2") == Identity(
        "krb5",
        "1.22.2",
        Identification.PATTERN,
        cpe="cpe:2.3:a:mit:kerberos_5:1.22.2:*:*:*:*:*:*:*",
    )
    bare = Rule("lib", re.compile(rb"v(\d)"), "v1", "1")
    assert bare.identity("1") == Identity("lib", "1", Identification.PATTERN)


@pytest.mark.parametrize(
    ("version", "licence"), [("2.4.9", "Old"), ("2.5.0", "New"), ("10.0", "New")]
)
def test_the_licence_of_a_version_is_the_one_of_the_newest_start_under_it(
    tmp_path: Path, version: str, licence: str
) -> None:
    table = tmp_path / "libraries.toml"
    table.write_text(
        'lib = { pattern = "v(1)", example = "v1", example_version = "1", '
        'licences = { "0" = "Old", "2.5" = "New" } }\n'
    )
    [rule] = load_rules(table)
    assert (rule.name, rule.identity(version).licence) == ("lib", licence)


def test_a_line_that_is_not_a_table_is_refused(tmp_path: Path) -> None:
    table = tmp_path / "libraries.toml"
    table.write_text('lib = "OpenSSL"\n')
    with pytest.raises(StepError, match="lib has no pattern"):
        load_rules(table)


def test_an_npm_licence_written_as_an_object_is_not_read(tmp_path: Path) -> None:
    modules = tmp_path / "action" / "node_modules"
    npm(modules, "pkg", "1.0.0", {"libx.so.1": elf()})
    (modules / "pkg" / "package.json").write_text(
        '{"name": "pkg", "version": "1.0.0", "license": {"type": "MIT"}}'
    )
    [library] = shipped(tmp_path / "action", RULES)
    assert library.package == Package("pkg", "1.0.0", None)


def test_what_a_package_sbom_lacks_is_taken_from_the_files(tmp_path: Path) -> None:
    info = install(
        site(tmp_path), "lib", "1.0", {"lib/libcrypto.so.3": elf("OpenSSL 3.5.9 29 Sep 2026")}
    )
    sbom(info, {"name": "openssl", "version": "3.5.9"})
    [library] = shipped(tmp_path / "env", RULES)
    assert library.identity == replace(
        RULES[0].identity("3.5.9"), identification=Identification.SBOM
    )


def test_a_broken_package_does_not_hide_the_ones_after_it(tmp_path: Path) -> None:
    packages = site(tmp_path)
    broken = install(packages, "a", "1.0", {"a/liba.so.1": elf()})
    (broken / "RECORD").unlink()
    install(packages, "b", "1.0", {"b/libb.so.1": elf()})
    owners = {lib.paths: lib.package for lib in shipped(tmp_path / "env", RULES)}
    assert owners[("b/libb.so.1",)] == Package("b", "1.0", None)


def test_a_bundled_component_without_a_version_is_skipped_not_the_next(tmp_path: Path) -> None:
    info = install(site(tmp_path), "lib", "1.0", {})
    sbom(
        info,
        {"name": "zlib"},
        {
            "name": "zstd",
            "version": "1.5.7",
            "cpe": "cpe:2.3:a:facebook:zstandard:1.5.7:*:*:*:*:*:*:*",
            "purl": 3,
        },
        {"name": "lz4", "version": "1.10.0", "cpe": 7},
    )
    assert [lib.identity for lib in shipped(tmp_path / "env", RULES)] == [
        Identity(
            "zstd",
            "1.5.7",
            Identification.SBOM,
            cpe="cpe:2.3:a:facebook:zstandard:1.5.7:*:*:*:*:*:*:*",
        ),
        Identity("lz4", "1.10.0", Identification.SBOM),
    ]


def test_a_nested_npm_library_the_tests_load_is_marked(tmp_path: Path) -> None:
    files = {"libq.so.2": elf()}
    run = tmp_path / "run" / "node_modules"
    npm(run, "outer", "1.0.0", {})
    npm(run / "outer" / "node_modules", "inner", "0.1.0", files)
    tests = tmp_path / "tests" / "node_modules"
    npm(tests, "outer", "1.0.0", {})
    npm(tests / "outer" / "node_modules", "inner", "0.1.0", files)
    npm(tests, "broken", "1.0.0", {"libz.so.1": elf()})
    (tests / "broken" / "package.json").write_text("{")
    loaded = [f"{tests}/outer/node_modules/inner/libq.so.2", f"{tests}/broken/libz.so.1"]
    found = inventory(tmp_path / "run", RULES, loaded)
    assert [(lib.identity.name, lib.loaded) for lib in found.libraries] == [("libq", True)]
    assert found.outside == [f"{tests}/broken/libz.so.1"]
