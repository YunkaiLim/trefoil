"""How big a bot may be, counted the same way for every lane.

The owner asked for a hard cap on lines; lines reward dense layout, so the cap is on code
tokens of one fixed language (Python), as agreed in the main chat. Comments, blank lines and
indentation are free. A long string or number costs extra, so a table of answers cannot hide
in one literal."""

from __future__ import annotations

import io
import tokenize
from dataclasses import dataclass

MAX_BYTES = 64 * 1024  # nothing larger is even read
_FREE = {
    tokenize.COMMENT, tokenize.NL, tokenize.NEWLINE, tokenize.INDENT, tokenize.DEDENT,
    tokenize.ENCODING, tokenize.ENDMARKER,
}
_LITERAL_UNIT = 16  # characters of a literal that cost one more token


@dataclass(frozen=True)
class Size:
    tokens: int
    lines: int  # lines that hold code
    problem: str = ""  # set when the source cannot be counted


def count_tokens(source: str) -> Size:
    if len(source.encode("utf-8", errors="replace")) > MAX_BYTES:
        return Size(0, 0, f"larger than {MAX_BYTES} bytes")
    tokens = 0
    lines: set[int] = set()
    try:
        for token in tokenize.generate_tokens(io.StringIO(source).readline):
            if token.type in _FREE:
                continue
            tokens += 1
            if token.type in (tokenize.STRING, tokenize.NUMBER) or token.type == getattr(tokenize, "FSTRING_MIDDLE", -1):
                tokens += len(token.string) // _LITERAL_UNIT
            lines.update(range(token.start[0], token.end[0] + 1))
    except (tokenize.TokenError, IndentationError, SyntaxError) as exc:
        return Size(0, 0, f"not valid Python: {exc}")
    return Size(tokens, len(lines))
