"""Contract for the numbers of architectural decision records (ADRs).

``docs/documentation-style-guide.md`` gives every ADR a unique four-digit
number. Two branches can each take the next free number, and Git merges both
because the file names differ. These tests make the second pull request fail
until its ADR is renumbered.
"""

import collections
import pathlib
import re

import hypothesis
import hypothesis.strategies as st
import pytest

_ADR_DIR = pathlib.Path(__file__).parents[1] / "docs" / "adrs"
_ADR_NAME = re.compile(r"adr-(?P<number>\d{4})-[a-z0-9]+(?:-[a-z0-9]+)*\.md")


def _file_names(directory: pathlib.Path) -> list[str]:
    """Return every file name in ``directory``, whatever its extension."""
    return [path.name for path in directory.iterdir() if path.is_file()]


def _misnamed(names: list[str]) -> list[str]:
    """Return the names that do not follow the ADR naming pattern."""
    return sorted(name for name in names if not _ADR_NAME.fullmatch(name))


def _shared_numbers(names: list[str]) -> dict[str, list[str]]:
    """Return each ADR number that more than one file name uses."""
    by_number: dict[str, list[str]] = collections.defaultdict(list)
    for name in sorted(names):
        if match := _ADR_NAME.fullmatch(name):
            by_number[match["number"]].append(name)
    return {number: found for number, found in by_number.items() if len(found) > 1}


@pytest.mark.parametrize(
    ("names", "expected"),
    [
        pytest.param(["adr-0001-a.md", "adr-0002-b.md"], {}, id="unique"),
        pytest.param(
            ["adr-0002-b.md", "adr-0001-c.md", "adr-0001-a.md"],
            {"0001": ["adr-0001-a.md", "adr-0001-c.md"]},
            id="shared",
        ),
    ],
)
def test_shared_numbers_reports_only_clashes(
    names: list[str], expected: dict[str, list[str]]
) -> None:
    """Only a number that two files use is reported, with both names."""
    assert _shared_numbers(names) == expected, names


@hypothesis.given(numbers=st.lists(st.integers(min_value=0, max_value=20)))
def test_shared_numbers_groups_every_repeated_number(numbers: list[int]) -> None:
    """Exactly the repeated numbers are reported, each with all its files."""
    names = [f"adr-{number:04}-title-{i}.md" for i, number in enumerate(numbers)]
    repeated = {number for number in numbers if numbers.count(number) > 1}
    expected = {
        f"{number:04}": sorted(
            name for name, used in zip(names, numbers, strict=True) if used == number
        )
        for number in repeated
    }

    assert _shared_numbers(names) == expected, names


def test_misnamed_files_are_found_in_a_directory(tmp_path: pathlib.Path) -> None:
    """A name in another case, extension or number width is reported."""
    wrong = ["adr-0035-a.MD", "adr-035-b.md", "adr-0035-C.md", "adr-0035.md"]
    for name in ("adr-0035-valid.md", *wrong):
        (tmp_path / name).touch()

    assert _misnamed(_file_names(tmp_path)) == sorted(wrong), wrong


def test_adr_files_follow_the_naming_pattern() -> None:
    """Every ADR name carries a number, so none escapes the clash check."""
    names = _file_names(_ADR_DIR)

    assert names, f"expected ADRs in {_ADR_DIR}"
    assert _misnamed(names) == [], "name ADRs adr-nnnn-title-slug.md"


def test_adr_numbers_are_unique() -> None:
    """No two ADRs share a number."""
    clashes = _shared_numbers(_file_names(_ADR_DIR))

    assert clashes == {}, (
        "renumber the later ADR as docs/documentation-style-guide.md describes"
    )
