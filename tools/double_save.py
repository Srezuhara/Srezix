"""
One submit, two saves: a form that saves, and a parent that saves it again.

    // AddBookForm.jsx                         // App.jsx
    const saved = await api.post('/books', …)  <AddBookForm onAdd={handleAdd} />
    onAdd(saved)                               const handleAdd = async (book) => {
                                                 await api.post('/books', book)

Every book is stored twice; or, where the parent expected `(title, author)`,
the second request is refused and the page shows an error for a save that
worked. Builds `bdfc52ab` and `0e04e165` (2026-12-29) both shipped it.

The form is complete on its own, so the parent's request is the one to go.
Only what is unambiguous is changed: one handler, given to one child, sending
one POST to the very address the child has just posted to. Everything else is
left alone, for the browser check to report. No LLM.
"""

from __future__ import annotations

import re
from pathlib import Path

from tools.api_contract import _path_pattern, _skipped
from tools.js_text import CLIENT, args_at, close_of, mask

_EXTS = (".jsx", ".tsx", ".js", ".ts")
_ID = r"[A-Za-z_$][\w$]*"
_POST = re.compile(CLIENT + r"\s*\.\s*post\s*(?=\()")
SAVED = "savedItem"


def _address(literal: str) -> str | None:
    """A quoted, constant path as a comparable address, or None."""
    m = re.fullmatch(r"""(['"`])([^'"`$]*)\1""", literal.strip())
    if not m:
        return None
    path = _path_pattern(m.group(2))
    return path[4:] if path.startswith("/api/") else path


def _posts(text: str, masked: str, a: int, b: int) -> list[dict] | None:
    """Every `api.post(...)` in [a, b); None if one cannot be read."""
    found = []
    for m in _POST.finditer(masked, a, b):
        args = args_at(text, masked, m.end())
        if args is None or not args[0]:
            return None
        found.append({"start": m.start(), "end": args[1], "args": args[0],
                      "address": _address(args[0][0])})
    return found


def _function_around(masked: str, pos: int) -> tuple[int, int] | None:
    """The innermost function body `{…}` containing `pos`."""
    best = None
    for m in re.finditer(r"\{", masked[:pos]):
        end = close_of(masked, m.start())
        if end is None or end < pos:
            continue
        before = masked[max(0, m.start() - 300): m.start()].rstrip()
        if before.endswith("=>") or re.search(
                r"\bfunction\b[^{}]*\([^{}]*\)$|\bfunction\b\s*[\w$]*\s*\(.*\)$",
                before, re.S):
            best = (m.start(), end)
    return best


def _child_reports_save(text: str, prop: str) -> dict | None:
    """
    {"address", "passes_response"} when the child POSTs and then calls `prop`.
    """
    masked = mask(text)
    posts = _posts(text, masked, 0, len(masked))
    if not posts or len(posts) != 1 or posts[0]["address"] is None:
        return None
    post = posts[0]
    body = _function_around(masked, post["start"])
    if body is None:
        return None
    calls = [m for m in re.finditer(
        r"(?<![\w$])(?:props\s*\.\s*)?" + re.escape(prop) + r"\s*(?:\?\.\s*)?(?=\()", masked)]
    if len(calls) != 1 or not post["end"] <= calls[0].start() < body[1]:
        return None
    # `else`/`catch` between them: the callback belongs to the OTHER outcome.
    if re.search(r"\b(?:else|catch|return)\b", masked[post["end"]: calls[0].start()]):
        return None
    got = args_at(text, masked, calls[0].end())
    if got is None:
        return None

    names = set()
    before = masked[: post["start"]]
    m = re.search(rf"\b(?:const|let|var)\s+({_ID})\s*=\s*await\s*$", before)
    if m:
        names |= {m.group(1), m.group(1) + ".data"}
    m = re.search(r"\b(?:const|let|var)\s*\{\s*data\s*\}\s*=\s*await\s*$", before)
    if m:
        names.add("data")
    m = re.match(rf"\s*\.\s*then\s*\(\s*(?:async\s*)?\(?\s*({_ID})\s*\)?\s*=>",
                 masked[post["end"]:])
    if m:
        names |= {m.group(1), m.group(1) + ".data"}
    return {"address": post["address"],
            "passes_response": bool(got[0]) and got[0][0] in names}


def _handler(text: str, masked: str, name: str) -> dict | None:
    """Where `name`'s parameters and body are, for a function defined once."""
    pat = re.compile(
        rf"\bconst\s+{re.escape(name)}\s*=\s*(?:(?:React\s*\.\s*)?useCallback\s*\(\s*)?"
        rf"(?:async\s*)?(?P<p>\(|{_ID}(?=\s*=>))"
        rf"|\bfunction\s+{re.escape(name)}\s*(?P<f>\()")
    hits = list(pat.finditer(masked))
    if len(hits) != 1:
        return None
    m = hits[0]
    group = "p" if m.group("p") else "f"
    start = m.start(group)
    if masked[start] == "(":
        got = args_at(text, masked, start)
        if got is None:
            return None
        params, end = got
    else:
        params, end = [m.group("p")], m.end("p")
    opener = re.compile(r"\s*=>\s*(?=\{)|\s*(?=\{)").match(masked, end)
    if not opener:
        return None
    close = close_of(masked, opener.end())
    if close is None:
        return None
    return {"params": params, "p0": start, "p1": end,
            "body": (opener.end(), close), "def": m.start()}


def _uses(masked: str, name: str, spans: list[tuple[int, int]]) -> int:
    pat = re.compile(rf"(?<![\w$.]){re.escape(name)}(?![\w$])")
    return sum(len(pat.findall(masked[a:b])) for a, b in spans)


def _edit(text: str, handler: dict, post: dict, passes_response: bool) -> str | None:
    """The parent's text with its repeated request taken out, or None."""
    masked = mask(text)
    a, b = handler["body"]
    start, end = post["start"], post["end"]
    awaited = re.search(r"\bawait\s*$", masked[:start])
    if awaited:
        start = awaited.start()
    chained = re.match(r"\s*\.", masked[end:])
    before = masked[a + 1: start].rstrip()
    alone = (bool(awaited) and not chained
             and (not before or before[-1] in ";{}")
             or bool(awaited) and not chained
             and re.search(r"\n[ \t]*$", masked[:start]) is not None
             and before[-1:] not in "=(,?:&|+[")

    if alone:
        # The result is not used: the whole statement goes.
        stop = end + (re.match(r"[ \t]*;?[ \t]*\n?", text[end:]).end())
        line = re.search(r"[ \t]*$", text[:start]).start()
        return text[:line] + text[stop:]

    then_unused = bool(chained and re.match(r"\s*\.\s*then\s*\(\s*\(\s*\)\s*=>", masked[end:]))
    if chained and not re.match(r"\s*\.\s*(?:then|catch|finally)\b", masked[end:]):
        return None
    if not passes_response and not then_unused:
        return None                    # the parent needs an item it is not given

    params = handler["params"]
    simple = [p for p in params if re.fullmatch(_ID, p)]
    rest = [(a, start), (end, b)]
    sends = post["args"][1] if len(post["args"]) > 1 else ""
    if len(params) == 1 and simple and sends == params[0]:
        name, new_params = params[0], None       # already treats it as the item
    else:
        names = re.findall(_ID, " ".join(params))
        if any(_uses(masked, n, rest) for n in names) \
                or re.search(rf"\b{SAVED}\b", masked):
            return None                # `title.trim()` on what is now an object
        name, new_params = SAVED, f"({SAVED})"
    value = f"Promise.resolve({'' if then_unused and not passes_response else name})" \
        if chained else name
    out = text[:start] + value + text[end:]
    if new_params:
        out = out[: handler["p0"]] + new_params + out[handler["p1"]:]
    return out


def _resolve(importer: Path, spec: str) -> Path | None:
    base = (importer.parent / spec)
    for cand in [base] + [base.with_name(base.name + e) for e in _EXTS]:
        if cand.is_file():
            return cand
    return None


def _children(text: str, masked: str, path: Path):
    """(child file, prop, handler name) for every `<Child prop={handler}`."""
    for m in re.finditer(rf"""^\s*import\s+({_ID})\s+from\s+(['"])(\.[^'"]+)\2""",
                         text, re.M):
        child = _resolve(path, m.group(3))
        if child is None or child.suffix not in _EXTS:
            continue
        for tag in re.finditer(rf"<{re.escape(m.group(1))}(?![\w$.])", masked):
            depth, i = 0, tag.end()
            while i < len(masked) and not (masked[i] == ">" and depth == 0):
                depth += {"{": 1, "}": -1}.get(masked[i], 0)
                i += 1
            for p in re.finditer(rf"({_ID})\s*=\s*\{{\s*({_ID})\s*\}}",
                                 masked[tag.end(): i]):
                yield child, p.group(1), p.group(2)


def find_double_saves(project_dir) -> list[dict]:
    """
    Every parent that repeats the save its child has just made.

    `fixed` holds the parent's corrected text, or None when the shape is not
    one this can rewrite safely.
    """
    root = Path(project_dir)
    found: list[dict] = []
    for path in sorted(root.rglob("*")):
        try:
            if (path.suffix not in _EXTS or _skipped(path.relative_to(root))
                    or not path.is_file() or ".test." in path.name):
                continue
            text = path.read_text(encoding="utf-8")
            if "post" not in text:
                continue
            masked = mask(text)
            for child, prop, name in list(_children(text, masked, path)):
                handler = _handler(text, masked, name)
                if handler is None:
                    continue
                posts = _posts(text, masked, *handler["body"])
                if not posts or len(posts) != 1 or posts[0]["address"] is None:
                    continue
                saved = _child_reports_save(child.read_text(encoding="utf-8"), prop)
                if saved is None or saved["address"] != posts[0]["address"]:
                    continue
                # Used anywhere else too, its request may be the only one there.
                once = _uses(masked, name, [(0, len(masked))]) == 2
                fixed = _edit(text, handler, posts[0],
                              saved["passes_response"]) if once else None
                if fixed is not None and not _balanced(fixed):
                    fixed = None
                found.append({
                    "file": path.relative_to(root).as_posix(),
                    "child": child.name, "prop": prop, "handler": name,
                    "address": saved["address"], "fixed": fixed})
        except Exception:
            continue
    return found


def _balanced(text: str) -> bool:
    masked, i = mask(text), 0
    while True:
        m = re.compile(r"[({\[)}\]]").search(masked, i)
        if not m:
            return True
        end = close_of(masked, m.start())
        if end is None:
            return False
        i = end + 1


def describe(found: dict) -> str:
    return (f"{found['file']}: `{found['handler']}` posts to {found['address']} "
            f"again after {found['child']} has already saved")


def repair_double_saves(project_dir, write) -> tuple[list[str], list[str]]:
    """
    Take the repeated request out of each parent. `write(rel, text)` stores it.

    Returns (descriptions repaired, descriptions left alone).
    """
    done, left = [], []
    for _ in range(4):                 # one file can hold more than one handler
        found = find_double_saves(project_dir)
        left = [describe(f) for f in found if f["fixed"] is None]
        todo = next((f for f in found if f["fixed"] is not None), None)
        if todo is None:
            break
        write(todo["file"], todo["fixed"])
        done.append(describe(todo))
    return done, left
