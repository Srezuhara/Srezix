"""
Just enough JavaScript reading for the checks that need a call's arguments.

There is no JS parser on the Python side. `mask` blanks strings and comments at
equal length, so a bracket inside a string cannot unbalance a match and every
offset still points into the original text. Anything that does not balance
returns None: callers must treat that as "cannot judge".
"""

from __future__ import annotations

#: A name that sends requests: `api`, and a wrapper such as `expenseApi`.
CLIENT = r"(?<![\w$.])(?:api|[A-Za-z_$][\w$]*Api|axios|client|http)"

_OPEN = {"(": ")", "{": "}", "[": "]"}


def mask(text: str) -> str:
    """`text` with the inside of strings and comments replaced by spaces."""
    out = list(text)
    i, n = 0, len(text)

    def blank(a: int, b: int) -> None:
        for k in range(a, min(b, n)):
            if out[k] != "\n":
                out[k] = " "

    while i < n:
        c = text[i]
        if text.startswith("//", i) and (i == 0 or text[i - 1] != ":"):
            end = text.find("\n", i)
            end = n if end < 0 else end
            blank(i, end)
            i = end
        elif text.startswith("/*", i):
            end = text.find("*/", i + 2)
            end = n if end < 0 else end + 2
            blank(i, end)
            i = end
        elif c in "'\"`":
            j = i + 1
            while j < n and text[j] != c:
                if text[j] == "\n" and c != "`":
                    break
                j += 2 if text[j] == "\\" else 1
            if j < n and text[j] == c:
                blank(i + 1, j)
                i = j + 1
            else:
                i += 1             # an apostrophe in JSX text, not a string
        else:
            i += 1
    return "".join(out)


def close_of(masked: str, start: int) -> int | None:
    """The offset of the bracket that closes the one at `start`."""
    stack = []
    for i in range(start, len(masked)):
        c = masked[i]
        if c in _OPEN:
            stack.append(_OPEN[c])
        elif c in ")}]":
            if not stack or stack.pop() != c:
                return None
            if not stack:
                return i
    return None


def args_at(text: str, masked: str, start: int):
    """([argument texts], offset after the `)`) of the `(` at `start`, or None."""
    end = close_of(masked, start) if masked[start: start + 1] == "(" else None
    if end is None:
        return None
    parts, depth, last = [], 0, start + 1
    for i in range(start + 1, end):
        c = masked[i]
        if c in _OPEN:
            depth += 1
        elif c in ")}]":
            depth -= 1
        elif c == "," and depth == 0:
            parts.append(text[last:i].strip())
            last = i + 1
    tail = text[last:end].strip()
    if tail:
        parts.append(tail)
    return parts, end + 1
