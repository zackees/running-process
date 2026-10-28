"""Find bounded failure and warning evidence in a retained coverage log."""

from __future__ import annotations

import re
from collections import deque
from pathlib import Path

_CHUNK = 4096
_OVERLAP = 256
_MAX_ITEM_BYTES = 300
_MAX_OUTPUT = 3072
_MATCH = re.compile(r"\b(error|failed|failure|panic|warning|traceback)\b|^E\s{2,}", re.IGNORECASE)
_ANSI = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")
_PASS_RESULT = re.compile(
    r"^\s*(?:PASS(?:ED)?(?:\s|$)|test\s+.*\s+\.{3}\s+ok(?:\s|$)|"
    r"tests?[/\\].+\s+PASSED(?:\s|$))",
    re.IGNORECASE,
)
_EXPLICIT_DIAGNOSTIC = re.compile(r"\b(?:error|warning)(?:\[[^]]+\])?\s*:|^E\s{2,}", re.IGNORECASE)


def _clean(text: str) -> str:
    text = _ANSI.sub("", text)
    return "".join(
        char
        for char in text
        if (char.isprintable() or char in "\n\t")
        and not ("\u202a" <= char <= "\u202e" or "\u2066" <= char <= "\u2069")
    )


def failure_excerpt(log: Path) -> str:
    """Stream the whole log with fixed memory, retaining early and late signals.

    Logical-line state survives chunk boundaries. The complete log remains
    the authority for omitted diagnostics.
    """
    first: list[str] = []
    last: deque[str] = deque(maxlen=3)
    global_explicit_first: list[str] = []
    global_explicit_last: deque[str] = deque(maxlen=1)
    signals = 0
    prefix = b""
    tail = b""
    carry = b""
    line_first: list[tuple[int, str]] = []
    line_last: deque[tuple[int, str]] = deque(maxlen=3)
    explicit_first: list[tuple[int, str]] = []
    explicit_last: deque[tuple[int, str]] = deque(maxlen=3)
    line_count = 0
    explicit_count = 0
    have_line = False

    def finish_line() -> None:
        nonlocal signals
        # The prefix and tail are sufficient to identify common PASS formats
        # without holding arbitrarily long test output in memory.
        shape = _clean((prefix + b" " + tail).decode("utf-8", errors="replace"))
        passing = _PASS_RESULT.search(shape) is not None
        explicit_candidates = set(explicit_first) | set(explicit_last)
        candidates = set(explicit_candidates)
        if not passing:
            candidates |= set(line_first) | set(line_last)
        signals += explicit_count if passing else line_count
        for index, item in sorted(candidates):
            if (index, item) in explicit_candidates:
                if not global_explicit_first:
                    global_explicit_first.append(item)
                global_explicit_last.append(item)
            if last and item == last[-1]:
                continue
            if len(first) < 3:
                first.append(item)
            last.append(item)

    with log.open("rb") as stream:
        while block := stream.readline(_CHUNK):
            have_line = True
            if len(prefix) < _OVERLAP:
                prefix += block[: _OVERLAP - len(prefix)]
            tail = (tail + block)[-_CHUNK:]
            combined = carry + block
            text = _clean(combined.decode("utf-8", errors="replace"))
            for match in _MATCH.finditer(text):
                leading = text[max(0, match.start() - 60) : match.start()]
                leading = leading.encode("utf-8")[-90:].decode("utf-8", errors="ignore")
                suffix_budget = _MAX_ITEM_BYTES - len(leading.encode("utf-8"))
                suffix = text[match.start() :].encode("utf-8")[:suffix_budget]
                item = (leading + suffix.decode("utf-8", errors="ignore")).strip()
                if not item:
                    continue
                explicit = _EXPLICIT_DIAGNOSTIC.match(text[match.start() :]) is not None
                line_count += 1
                candidate = (line_count, item)
                if explicit:
                    explicit_count += 1
                    if len(explicit_first) < 3:
                        explicit_first.append(candidate)
                    explicit_last.append(candidate)
                else:
                    if len(line_first) < 3:
                        line_first.append(candidate)
                    line_last.append(candidate)
            if block.endswith(b"\n"):
                finish_line()
                prefix = tail = carry = b""
                line_first.clear()
                line_last.clear()
                explicit_first.clear()
                explicit_last.clear()
                line_count = explicit_count = 0
                have_line = False
            else:
                carry = combined[-_OVERLAP:]
    if have_line:
        finish_line()
    selected: list[str] = []
    for item in (*first, *global_explicit_first, *global_explicit_last, *last):
        if item not in selected:
            selected.append(item)
    if not selected:
        return "No failure or warning marker found; inspect the retained log."
    output = "\n".join(selected)
    encoded = output.encode("utf-8")
    if len(encoded) > _MAX_OUTPUT:
        output = encoded[:_MAX_OUTPUT].decode("utf-8", errors="ignore")
    if signals > len(selected) or len(encoded) > _MAX_OUTPUT:
        output += "\nAdditional diagnostics are in the retained log."
    return output
