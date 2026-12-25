"""Load the runnable examples published in user-facing documents.

The documentation style guide requires every fenced example in a user-facing
document to follow a ``<!-- tested-example: <identifier> -->`` marker, so that
tests run the shipped text instead of a copy. Integration tests and behavioural
scenarios both load examples through this module. It rejects unmarked and
unterminated fences, and missing, duplicate or detached markers.
"""

import dataclasses as dc
import hashlib
import pathlib
import re
import typing as typ

if typ.TYPE_CHECKING:
    import collections.abc as cabc

_USERS_GUIDE = pathlib.Path(__file__).parents[1] / "docs" / "users-guide.md"
_FENCE = re.compile(r"\s*(?P<ticks>`{3,}|~{3,})(?P<info>.*)")
_MARKER = re.compile(r"<!--\s*tested-example\b:?\s*(?P<identifier>\S*)\s*-->")

# Examples published before this loader existed, identified by content. When
# changing one, mark it, test it and delete its entry. Never add an entry.
_UNMARKED_USERS_GUIDE_EXAMPLES = frozenset({
    # Retrieve QA evaluations from the CLI
    "78f8f70aaafb",
    "f0b7dc0b93a7",
    # Generate and download a no-QA draft
    "b816a9488e01",
    # Guest biographies
    "c3dfcea359b9",
    # REST API reference
    "540f5cf33d3b",
    "cb80eb988824",
    "463dc49681cc",
    # HTTP service health and runtime
    "b534661683d1",
    "87ffb007fe5f",
    # Migration note for the next minor release
    "36d4f469f8c7",
    "de0b95d2dae9",
    "e962a5e275ed",
    # Logging
    "df199e6ca3fd",
    "1c74c37ff8ce",
    # Command-line telemetry
    "e207f30cf2b5",
    "6f640b536364",
    # Worker runtime
    "7e3042dc1d4c",
    "0f385c7cc8cc",
    # Pricing snapshots
    "70059fe273d4",
    "736b23585697",
    "b601ddd293f0",
})


@dc.dataclass(slots=True)
class _ExampleScanner:
    """Collect marked examples by identifier, and unmarked ones by content."""

    lines: cabc.Iterator[tuple[int, str]]
    examples: dict[str, str] = dc.field(default_factory=dict)
    unmarked: dict[str, int] = dc.field(default_factory=dict)
    pending: tuple[int, str] | None = None

    def scan(self) -> None:
        """Read the whole document."""
        for number, line in self.lines:
            if fence := _FENCE.fullmatch(line.rstrip("\n")):
                self._store(number, self._read_block(number, fence["ticks"]))
                continue
            if line.strip():
                self._require_no_pending_marker()
            if marker := _MARKER.fullmatch(line.strip()):
                self.pending = (number, _require_identifier(number, marker))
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

    def _store(self, start: int, code: str) -> None:
        """File one example under its marker, or note where it is unmarked."""
        if self.pending is None:
            first = self.unmarked.setdefault(example_digest(code), start)
            if first != start:
                msg = f"line {start}: unmarked example repeats line {first}"
                raise ValueError(msg)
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


def example_digest(code: str) -> str:
    """Return the short content digest that identifies an unmarked example."""
    return hashlib.sha256(code.encode()).hexdigest()[:12]


def _require_identifier(number: int, marker: re.Match[str]) -> str:
    """Return the marker's identifier, or reject a marker without one."""
    if not marker["identifier"]:
        msg = f"line {number}: marker has no identifier"
        raise ValueError(msg)
    return marker["identifier"]


def load_tested_examples(
    markdown: str, *, known_unmarked: cabc.Set[str] = frozenset()
) -> dict[str, str]:
    r"""Return a document's marked examples, keyed by identifier.

    Parameters
    ----------
    markdown : str
        Full text of the published document.
    known_unmarked : collections.abc.Set[str], optional
        Digests, from ``example_digest``, of existing unmarked examples. The
        document must match them exactly, so adding, changing or replacing an
        unmarked example fails, and entries go as examples are marked.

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
    if new := scanner.unmarked.keys() - known_unmarked:
        lines = sorted(scanner.unmarked[digest] for digest in new)
        msg = f"unmarked example at lines {lines}: mark and test it"
        raise ValueError(msg)
    if stale := known_unmarked - scanner.unmarked.keys():
        msg = f"known unmarked examples no longer exist: {sorted(stale)}"
        raise ValueError(msg)
    return scanner.examples


def load_users_guide_examples() -> dict[str, str]:
    """Return the marked examples of ``docs/users-guide.md``."""
    return load_tested_examples(
        _USERS_GUIDE.read_text(encoding="utf-8"),
        known_unmarked=_UNMARKED_USERS_GUIDE_EXAMPLES,
    )
