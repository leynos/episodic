"""Load the runnable examples published in user-facing documents.

The documentation style guide requires every fenced example in a user-facing
document to follow a ``<!-- tested-example: <identifier> -->`` marker, so that
tests run the shipped text instead of a copy. Integration tests and behavioural
scenarios both load examples through this module. It rejects unmarked and
unterminated fences, and missing, duplicate or detached markers.
"""

import collections
import collections.abc as cabc
import dataclasses as dc
import pathlib
import re

_USERS_GUIDE = pathlib.Path(__file__).parents[1] / "docs" / "users-guide.md"
_FENCE = re.compile(r"\s*(?P<ticks>`{3,}|~{3,})(?P<info>.*)")
_MARKER = re.compile(r"<!--\s*tested-example\b:?\s*(?P<identifier>\S*)\s*-->")
_HEADING = re.compile(r"#{1,6} ")

# Examples published before this loader existed, counted by section. Lower a
# count when marking one of them and testing it. Never raise a count or add one.
_UNMARKED_USERS_GUIDE_EXAMPLES = {
    "#### Retrieve QA evaluations from the CLI": 2,
    "#### Generate and download a no-QA draft": 1,
    "#### Guest biographies": 1,
    "### REST API reference": 3,
    "### HTTP service health and runtime": 2,
    "### Migration note for the next minor release": 3,
    "### Logging": 2,
    "#### Command-line telemetry": 2,
    "### Worker runtime": 2,
    "#### Pricing snapshots": 3,
}


@dc.dataclass(slots=True)
class _ExampleScanner:
    """Collect marked examples, and count unmarked ones by section."""

    lines: cabc.Iterator[tuple[int, str]]
    examples: dict[str, str] = dc.field(default_factory=dict)
    unmarked: collections.Counter[str] = dc.field(default_factory=collections.Counter)
    heading: str = "(no heading)"
    pending: tuple[int, str] | None = None

    def scan(self) -> None:
        """Read the whole document."""
        for number, line in self.lines:
            if fence := _FENCE.fullmatch(line.rstrip("\n")):
                self._store(self._read_block(number, fence["ticks"]))
                continue
            if line.strip():
                self._require_no_pending_marker()
            if marker := _MARKER.fullmatch(line.strip()):
                self.pending = (number, _require_identifier(number, marker))
            elif _HEADING.match(line):
                self.heading = line.strip()
        self._require_no_pending_marker()

    def _read_block(self, start: int, ticks: str) -> str:
        """Consume lines up to the closing fence and return them."""
        body: list[str] = []
        for _, line in self.lines:
            text = line.strip()
            if len(text) >= len(ticks) and not text.strip(ticks[0]):
                return "".join(body)
            body.append(line)
        msg = f"line {start}: unterminated example"
        raise ValueError(msg)

    def _store(self, code: str) -> None:
        """File one example under its marker, or count it as unmarked."""
        if self.pending is None:
            self.unmarked[self.heading] += 1
            return
        number, identifier = self.pending
        self.pending = None
        if identifier in self.examples:
            msg = f"line {number}: duplicate identifier {identifier!r}"
            raise ValueError(msg)
        self.examples[identifier] = code

    def _require_no_pending_marker(self) -> None:
        """Reject a marker that something other than an example follows."""
        if self.pending is not None:
            number, identifier = self.pending
            msg = f"line {number}: marker {identifier!r} is not followed by an example"
            raise ValueError(msg)


def _require_identifier(number: int, marker: re.Match[str]) -> str:
    """Return the marker's identifier, or reject a marker without one."""
    if not marker["identifier"]:
        msg = f"line {number}: marker has no identifier"
        raise ValueError(msg)
    return marker["identifier"]


def load_tested_examples(
    markdown: str, *, known_unmarked: cabc.Mapping[str, int] | None = None
) -> dict[str, str]:
    r"""Return a document's marked examples, keyed by identifier.

    Parameters
    ----------
    markdown : str
        Full text of the published document.
    known_unmarked : collections.abc.Mapping[str, int] or None, optional
        Number of existing unmarked examples under each heading. The document
        must match it exactly, so a new unmarked example fails and the allowance
        shrinks as examples are marked.

    Returns
    -------
    dict[str, str]
        The text inside each marked fence.

    Raises
    ------
    ValueError
        If a fence is unmarked or unterminated, or a marker is detached or has a
        missing or duplicate identifier.

    Examples
    --------
    >>> load_tested_examples("<!-- tested-example: list -->\n```sh\nls\n```\n")
    {'list': 'ls\n'}
    """
    scanner = _ExampleScanner(enumerate(markdown.splitlines(keepends=True), start=1))
    scanner.scan()
    allowed = dict(known_unmarked or {})
    if scanner.unmarked != allowed:
        msg = (
            f"unmarked example count is {dict(scanner.unmarked)}, expected {allowed}: "
            "mark and test each new example"
        )
        raise ValueError(msg)
    return scanner.examples


def load_users_guide_examples() -> dict[str, str]:
    """Return the marked examples of ``docs/users-guide.md``."""
    return load_tested_examples(
        _USERS_GUIDE.read_text(encoding="utf-8"),
        known_unmarked=_UNMARKED_USERS_GUIDE_EXAMPLES,
    )
