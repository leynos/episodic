"""Check the loader that supplies published examples to the test suite.

``tests.documented_examples`` enforces the documentation style guide's rules for
user-facing examples. Each malformed document here breaks one rule, and the last
test applies every rule to the users' guide itself.
"""

import pytest

from tests.documented_examples import (
    load_tested_examples,
    load_users_guide_examples,
)

_MARKED = "<!-- tested-example: greet -->\n\n```python\nprint('hello')\n```\n"


def test_loader_returns_each_example_by_identifier() -> None:
    """Marked fences are returned verbatim, without their delimiters."""
    markdown = (
        f"# Guide\n\n{_MARKED}\n<!-- tested-example: nested -->\n"
        "````markdown\n```sh\nls\n```\n# Not a heading\n````\n"
    )
    expected = {
        "greet": "print('hello')\n",
        "nested": "```sh\nls\n```\n# Not a heading\n",
    }

    assert load_tested_examples(markdown) == expected, (
        "expected the published text of both examples"
    )


@pytest.mark.parametrize(
    ("markdown", "message"),
    [
        pytest.param(
            "## Setup\n\n```sh\nls\n```\n", "unmarked example.*Setup", id="unmarked"
        ),
        pytest.param(
            _MARKED.removesuffix("```\n"), "line 3: unterminated", id="unterminated"
        ),
        pytest.param(
            _MARKED.replace(" greet", ""), "line 1: .*identifier", id="no-identifier"
        ),
        pytest.param(_MARKED * 2, "duplicate identifier 'greet'", id="duplicate"),
        pytest.param(
            _MARKED.replace("\n\n", "\n\nSome text.\n\n"),
            "line 1: .*not followed by an example",
            id="detached-marker",
        ),
        pytest.param(
            "<!-- tested-example: greet -->\n",
            "line 1: .*not followed by an example",
            id="marker-at-end",
        ),
    ],
)
def test_loader_rejects_a_document_that_breaks_a_rule(
    markdown: str, message: str
) -> None:
    """Every broken rule stops the load, so no example is skipped silently."""
    with pytest.raises(ValueError, match=message):
        load_tested_examples(markdown)


def test_known_unmarked_examples_must_match_exactly() -> None:
    """The allowance covers existing examples only."""
    markdown = f"## Setup\n\n```sh\nls\n```\n\n{_MARKED}"
    allowance = {"## Setup": 1}

    assert list(load_tested_examples(markdown, known_unmarked=allowance)) == [
        "greet"
    ], "expected the allowed example to be skipped"
    with pytest.raises(ValueError, match="unmarked example"):
        load_tested_examples(_MARKED, known_unmarked=allowance)


def test_users_guide_obeys_the_example_rules() -> None:
    """The published guide loads, including the example that another test runs."""
    assert "users-guide-generation-metrics" in load_users_guide_examples(), (
        "expected the generation metrics example"
    )
