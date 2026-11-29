"""Licence names that packages write instead of an SPDX id, read as that id
before grant reads the SBOM: grant judges a name it does not know as unknown."""

from __future__ import annotations

from pathlib import Path

import pytest

from cronplane_kit.cli import KIT
from cronplane_kit.errors import StepError
from cronplane_kit.licence_names import load_names, name_in_sbom

NAMES = {"bsd 3-clause license": "BSD-3-Clause"}


def spdx(declared: str, *extracted: tuple[str, str]) -> dict[str, object]:
    return {
        "packages": [{"name": "a", "licenseDeclared": declared}],
        "hasExtractedLicensingInfos": [
            {"licenseId": ref, "extractedText": "NOASSERTION", "name": name}
            for ref, name in extracted
        ],
    }


def test_a_licence_ref_named_in_the_table_is_its_spdx_id() -> None:
    named = ("LicenseRef-BSD-3-Clause-License", "BSD 3-Clause License")
    assert name_in_sbom(spdx("LicenseRef-BSD-3-Clause-License", named), NAMES) == spdx(
        "BSD-3-Clause", named
    )


def test_the_name_is_read_without_its_case_and_spaces() -> None:
    named = ("LicenseRef-x", "  bsd 3-CLAUSE License ")
    assert name_in_sbom(spdx("LicenseRef-x", named), NAMES) == spdx("BSD-3-Clause", named)


def test_a_licence_ref_whose_name_is_not_in_the_table_stays() -> None:
    document = spdx("LicenseRef-x AND LicenseRef-y", ("LicenseRef-x", "BSD License"))
    assert name_in_sbom(document, NAMES) == document


def test_a_licence_ref_is_named_inside_an_expression_and_in_the_conclusion() -> None:
    infos = [{"licenseId": "LicenseRef-x", "name": "BSD 3-Clause License"}]
    document = {
        "packages": [
            {"name": "a", "licenseDeclared": "(LicenseRef-x OR GPL-2.0-only) AND LicenseRef-xy"},
            {"name": "b", "licenseConcluded": "LicenseRef-x"},
        ],
        "hasExtractedLicensingInfos": infos,
    }
    assert name_in_sbom(document, NAMES) == {
        "packages": [
            {"name": "a", "licenseDeclared": "(BSD-3-Clause OR GPL-2.0-only) AND LicenseRef-xy"},
            {"name": "b", "licenseConcluded": "BSD-3-Clause"},
        ],
        "hasExtractedLicensingInfos": infos,
    }


NOT_SPDX: list[object] = [
    "not an sbom",
    {"packages": "x", "hasExtractedLicensingInfos": "y"},
    {"packages": ["x", {"licenseDeclared": 1}], "hasExtractedLicensingInfos": ["z", {}]},
    {"hasExtractedLicensingInfos": [{"licenseId": 1, "name": "BSD 3-Clause License"}]},
    {
        "packages": [{"licenseDeclared": "LicenseRef-x"}],
        "hasExtractedLicensingInfos": [{"licenseId": "LicenseRef-x", "name": 1}],
    },
]


@pytest.mark.parametrize("document", NOT_SPDX)
def test_what_is_not_an_spdx_licence_stays(document: object) -> None:
    assert name_in_sbom(document, NAMES) == document


KIT_NAMES = load_names(KIT / "licences" / "names.toml")


@pytest.mark.parametrize(("name", "spdx_id"), KIT_NAMES.items())
def test_each_name_of_the_kit_table_is_read_as_its_id(name: str, spdx_id: str) -> None:
    named = ("LicenseRef-x", name)
    assert name_in_sbom(spdx("LicenseRef-x", named), KIT_NAMES) == spdx(spdx_id, named)


def test_the_kit_table_names_the_licence_of_pg8000() -> None:
    assert KIT_NAMES.get("bsd 3-clause license") == "BSD-3-Clause"


@pytest.mark.parametrize("text", [None, '"a" = '])
def test_a_table_that_cannot_be_read_says_why(tmp_path: Path, text: str | None) -> None:
    table = tmp_path / "names.toml"
    if text is not None:
        table.write_text(text)
    with pytest.raises(StepError, match=r"^names\.toml: "):
        load_names(table)


@pytest.mark.parametrize("spdx_id", ['"BSD 3-Clause"', '""', "3", '"MIT OR X"'])
def test_a_name_is_read_as_one_spdx_id_only(tmp_path: Path, spdx_id: str) -> None:
    table = tmp_path / "names.toml"
    table.write_text(f'"BSD 3-Clause License" = {spdx_id}\n')
    with pytest.raises(StepError, match=r"^names\.toml: BSD 3-Clause License: not an SPDX id"):
        load_names(table)


def test_a_name_written_twice_says_so(tmp_path: Path) -> None:
    table = tmp_path / "names.toml"
    table.write_text('"MIT License" = "MIT"\n" mit license" = "MIT"\n')
    with pytest.raises(StepError, match=r"^names\.toml:  mit license: written twice"):
        load_names(table)
