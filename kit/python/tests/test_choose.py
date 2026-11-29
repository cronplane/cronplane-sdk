"""The alternative of an SPDX `OR` the policy allows, chosen before grant reads
the SBOM: grant refuses an `OR` as soon as one alternative is refused."""

from __future__ import annotations

from pathlib import Path

import pytest

from cronplane_kit.choose import allowed_licences, choose, choose_in_sbom
from cronplane_kit.cli import KIT, main
from cronplane_kit.errors import StepError

ALLOWED = ("MIT", "Apache-2.0", "Unicode-3.0", "GNU-Lesser-*")


@pytest.mark.parametrize(
    ("expression", "chosen"),
    [
        ("Apache-2.0 OR GPL-2.0-only", "Apache-2.0"),
        ("GPL-2.0-only OR MIT", "MIT"),
        ("(MIT OR Apache-2.0) AND Unicode-3.0", "MIT AND Unicode-3.0"),
        (
            "GPL-3.0-only OR GNU-Lesser-General-Public-License-v3",
            "GNU-Lesser-General-Public-License-v3",
        ),
        ("mit or gpl-2.0-only", "mit"),
        ("(GPL-2.0-only OR MIT) AND Unicode-3.0 OR SSPL-1.0", "MIT AND Unicode-3.0"),
        ("SSPL-1.0 OR (GPL-2.0-only AND MIT)", "SSPL-1.0 OR (GPL-2.0-only AND MIT)"),
    ],
)
def test_an_or_keeps_its_first_allowed_alternative(expression: str, chosen: str) -> None:
    assert choose(expression, ALLOWED) == chosen


@pytest.mark.parametrize(
    "expression",
    [
        "GPL-3.0-only OR AGPL-3.0-only",
        "Apache-2.0 WITH LLVM-exception",
        "MIT AND (GPL-2.0-only OR SSPL-1.0)",
        "(MIT AND GPL-2.0-only) OR SSPL-1.0",
    ],
)
def test_an_expression_without_an_allowed_choice_reaches_grant_as_it_is(expression: str) -> None:
    assert choose(expression, ALLOWED) == expression


def test_a_licence_with_its_exception_is_one_choice() -> None:
    allowed = (*ALLOWED, "Apache-2.0 WITH LLVM-exception")
    assert choose("GPL-2.0-only OR Apache-2.0 WITH LLVM-exception", allowed) == (
        "Apache-2.0 WITH LLVM-exception"
    )


@pytest.mark.parametrize(
    "expression",
    [
        "",
        "MIT OR",
        "(MIT",
        "MIT)",
        "AND MIT",
        "MIT WITH",
        "( ) OR MIT",
        "WITH WITH x",
        "MIT OR )",
        "and OR MIT",
        "Apache-2.0 OR MIT WITH (",
        "Apache-2.0 OR MIT WITH )",
        "OR OR MIT",
        "WITH OR MIT",
    ],
)
def test_a_malformed_expression_reaches_grant_as_it_is(expression: str) -> None:
    assert choose(expression, ALLOWED) == expression


def test_the_policy_is_the_allow_list_of_grant_yaml() -> None:
    allowed = allowed_licences(KIT / "licences" / "grant.yaml")
    assert {"MIT", "Apache-2.0", "GNU-Lesser-General-Public-License-*"} <= set(allowed)
    assert "GPL-3.0-only" not in allowed


def test_the_allow_list_is_read_alone_with_or_without_its_indent(tmp_path: Path) -> None:
    policy = tmp_path / "grant.yaml"
    policy.write_text(
        "deny:\n  - GPL-3.0-only\nallow:\n  - MIT\n  # a comment\n"
        '  - "Apache-2.0 WITH LLVM-exception"\n- Zlib\nrequire-license: true\n'
    )
    assert allowed_licences(policy) == ["MIT", "Apache-2.0 WITH LLVM-exception", "Zlib"]


def test_an_item_before_any_key_is_not_allowed_and_a_name_keeps_its_letters(
    tmp_path: Path,
) -> None:
    policy = tmp_path / "grant.yaml"
    policy.write_text('- GPL-3.0-only\nallow:\n  - X11\n  - "MIT-X"\n')
    assert allowed_licences(policy) == ["X11", "MIT-X"]


def test_a_policy_that_cannot_be_read_says_why(tmp_path: Path) -> None:
    with pytest.raises(StepError, match=r"grant\.yaml: "):
        allowed_licences(tmp_path / "grant.yaml")


def test_the_choice_is_made_in_both_sbom_formats() -> None:
    spdx = {
        "packages": [
            {
                "name": "a",
                "licenseDeclared": "Apache-2.0 OR GPL-2.0-only",
                "licenseConcluded": "GPL-2.0-only OR MIT",
            },
            {"name": "b"},
            "x",
        ]
    }
    cyclonedx = {
        "components": [
            {
                "name": "c",
                "licenses": [
                    {"expression": "GPL-2.0-only OR MIT"},
                    {"license": {"id": "MIT"}},
                    "g",
                ],
            },
            {"name": "d", "licenses": "x"},
            {"name": "e"},
            "f",
        ]
    }
    assert choose_in_sbom(spdx, ALLOWED) == {
        "packages": [
            {"name": "a", "licenseDeclared": "Apache-2.0", "licenseConcluded": "MIT"},
            {"name": "b"},
            "x",
        ]
    }
    assert choose_in_sbom(cyclonedx, ALLOWED) == {
        "components": [
            {"name": "c", "licenses": [{"expression": "MIT"}, {"license": {"id": "MIT"}}, "g"]},
            {"name": "d", "licenses": "x"},
            {"name": "e"},
            "f",
        ]
    }
    assert choose_in_sbom("not an sbom", ALLOWED) == "not an sbom"


def grant_copy(sbom: Path, out: Path, names: Path = KIT / "licences" / "names.toml") -> int:
    policy = KIT / "licences" / "grant.yaml"
    with pytest.raises(SystemExit) as ended:
        main(
            [
                "grant-copy",
                str(sbom),
                "--policy",
                str(policy),
                "--names",
                str(names),
                "--out",
                str(out),
            ]
        )
    return int(str(ended.value.code))


def test_the_grant_copy_is_the_sbom_chosen(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    sbom, out = tmp_path / "sbom.json", tmp_path / "chosen.json"
    sbom.write_text('{"packages": [{"licenseDeclared": "GPL-2.0-only OR MIT"}]}')
    assert grant_copy(sbom, out) == 0
    assert out.read_text() == '{"packages": [{"licenseDeclared": "MIT"}]}'
    sbom.write_text("{not json")
    assert grant_copy(sbom, out) == 1
    assert capsys.readouterr().err.startswith("✗ grant-copy: ")


def test_the_grant_copy_reads_the_names_before_it_chooses(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    sbom, out = tmp_path / "sbom.json", tmp_path / "chosen.json"
    ref = '{"licenseId": "LicenseRef-x", "name": "BSD 3-Clause License"}'
    sbom.write_text(
        f'{{"packages": [{{"licenseDeclared": "GPL-2.0-only OR LicenseRef-x"}}], '
        f'"hasExtractedLicensingInfos": [{ref}]}}'
    )
    assert grant_copy(sbom, out) == 0
    assert '"licenseDeclared": "BSD-3-Clause"' in out.read_text()
    assert grant_copy(sbom, out, tmp_path / "names.toml") == 1
    assert capsys.readouterr().err.startswith("✗ grant-copy: names.toml: ")
