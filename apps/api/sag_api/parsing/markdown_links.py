"""HTTP link extraction shared by MCP evidence and answer attribution."""

import re
from collections.abc import Iterator

_HTTP_START = re.compile(r"https?://", re.IGNORECASE)
_CLOSING = {"(": ")", "[": "]", "{": "}"}


def iter_http_urls(text: str) -> Iterator[str]:
    """Keep paired destination brackets and stop at an enclosing Markdown delimiter."""
    position = 0
    while match := _HTTP_START.search(text, position):
        start, position = match.span()
        closing = []
        while position < len(text):
            char = text[position]
            if char.isspace() or char in "<>\"'`，。；：！？、（）【】《》":
                break
            if char == "\\" and position + 1 < len(text) and text[position + 1] in "()":
                position += 2
                continue
            if char in _CLOSING:
                closing.append(_CLOSING[char])
            elif char in ")]}":
                if not closing or closing.pop() != char:
                    break
            position += 1
        url = text[start:position]
        if not text[max(0, start - 2):start].endswith(("](", "<")):
            url = url.rstrip(".,;:!?")
        yield url.replace(r"\(", "(").replace(r"\)", ")")
