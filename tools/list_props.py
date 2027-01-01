"""
A list handed to a component that looks for the list inside it.

    <ExpenseList data={expenses} />      const expenses = data?.expenses ?? [];

`data` is the array, `data.expenses` is undefined, and `?? []` turns that into
"No expenses yet" for good (build `d2262d2f`, 2027-01-01). Each file is right
on its own, so neither the build nor the browser reports an error.

The child says what it wants: an object with those names. Where the parent
holds a state of every one of those names, it is given exactly that:

    <ExpenseList data={{ expenses, total }} />

Any other use of the prop, or any name the parent does not hold, and the page
is left alone. No LLM.
"""
from __future__ import annotations

import re
from pathlib import Path

from tools.api_contract import _skipped
from tools.double_save import _EXTS, _ID, _balanced
from tools.js_text import mask
from tools.lost_refresh import _tags, _word

_STATE = re.compile(rf"\bconst\s*\[\s*({_ID})\s*,\s*{_ID}\s*\]\s*=\s*"
                    rf"(?:React\s*\.\s*)?useState\s*\(\s*(\[\s*\])?")
_TAKES = re.compile(rf"\bexport\s+default\s+function\s+{_ID}\s*\(\s*\{{([^{{}}]*)\}}\s*\)\s*\{{")


def _wanted(text: str, prop: str) -> list[str] | None:
    """The names read from `prop`, when reading names is all that is done with it."""
    masked = mask(text)
    takes = list(_TAKES.finditer(masked))
    if len(takes) != 1 or prop not in [p.strip() for p in takes[0].group(1).split(",")]:
        return None
    names = []
    for m in re.finditer(_word(prop), masked):
        if takes[0].start() <= m.start() < takes[0].end():
            continue
        read = re.compile(rf"\s*(?:\?\.|\.)\s*({_ID})(?!\s*[\w$(])").match(masked, m.end())
        if not read:
            return None
        names.append(read.group(1))
    return list(dict.fromkeys(names))


def _plan(path: Path, text: str) -> tuple[str, list[str]] | None:
    masked = mask(text)
    states = {m.group(1): bool(m.group(2)) for m in _STATE.finditer(masked)}
    edits, what = [], []
    for tag in _tags(text, masked, path):
        for prop, held in dict.fromkeys(tag["props"]):     # `my-data` also reads as `data`
            if not states.get(held):            # not a list this page keeps
                continue
            wanted = _wanted(tag["file"].read_text(encoding="utf-8"), prop)
            if not wanted or held not in wanted or not states.keys() >= set(wanted):
                continue
            m = re.compile(rf"(?<![\w$-]){re.escape(prop)}\s*=\s*(\{{\s*{re.escape(held)}\s*\}})"
                           ).search(masked, tag["at"], tag["end"])
            edits.append((m.span(1), "{{ " + ", ".join(wanted) + " }}"))
            what.append(f"{tag['name']} is given `{prop}` as the object it reads")
    for (a, b), new in sorted(edits, reverse=True):
        text = text[:a] + new + text[b:]
    return (text, what) if edits and _balanced(text) else None


def repair_list_props(project_dir, write) -> list[str]:
    """Hand each list over as its component reads it. Returns what changed."""
    root, done = Path(project_dir), []
    for path in sorted(root.rglob("*.jsx")):
        try:
            rel = path.relative_to(root)
            if path.suffix not in _EXTS or _skipped(rel) or ".test." in path.name:
                continue
            plan = _plan(path, path.read_text(encoding="utf-8"))
            if plan:
                write(rel.as_posix(), plan[0])
                done += [f"{rel.as_posix()}: {w}" for w in plan[1]]
        except Exception:
            continue
    return done
