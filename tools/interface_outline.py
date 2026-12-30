"""
What an already-written file OFFERS, for the prompt that writes the next one.

A generator used to be shown the first 12 lines of each earlier file. For
Python those are imports: build `0e04e165` (2026-12-29) wrote a `routes.py`
that had seen one name of `services.py`, `_init_db`, so it used that as its
connection and invented three functions, and all 5 endpoints answered 500. For
React they are `useState` lines: `App.jsx` could not see that the form it
renders already saves, saved again, and stored every book twice.

An outline says what can be called and with what, in about the room those
lines took. Read-only, never raises, no LLM.
"""

from __future__ import annotations

import ast
import re

from tools.js_text import CLIENT, args_at, mask

_HTTP = {"get", "post", "put", "patch", "delete", "api_route", "websocket"}
_JS_EXTS = (".js", ".jsx", ".ts", ".tsx", ".mjs")


def _clip(text: str, limit: int) -> str:
    text = " ".join(text.split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _own_nodes(fn):
    """The nodes of a function's own body, not of functions nested in it."""
    stack = list(fn.body)
    while stack:
        node = stack.pop()
        yield node
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef,
                                 ast.Lambda, ast.ClassDef)):
            stack.extend(ast.iter_child_nodes(node))


def _behaviour(fn) -> str:
    """The two facts a caller gets wrong when it sees only a name."""
    nodes = list(_own_nodes(fn))
    if any(isinstance(n, (ast.Yield, ast.YieldFrom)) for n in nodes):
        return "" if fn.decorator_list else "  # generator: use with Depends()"
    if any(isinstance(n, ast.Return) and n.value is not None
           and not (isinstance(n.value, ast.Constant) and n.value.value is None)
           for n in nodes):
        return ""
    if any(isinstance(n, ast.Raise) for n in fn.body):
        return ""                                   # a stub, or always raises
    return "  # returns nothing"


def _signature(fn, compact: bool) -> str:
    kind = "async def" if isinstance(fn, ast.AsyncFunctionDef) else "def"
    if compact:
        names = [a.arg for a in fn.args.posonlyargs + fn.args.args
                 + fn.args.kwonlyargs]
        return f"{kind} {fn.name}({', '.join(names)})"
    returns = f" -> {ast.unparse(fn.returns)}" if fn.returns else ""
    return _clip(f"{kind} {fn.name}({ast.unparse(fn.args)}){returns}", 170) \
        + _behaviour(fn)


def _route(fn) -> str:
    for d in fn.decorator_list:
        if (isinstance(d, ast.Call) and isinstance(d.func, ast.Attribute)
                and d.func.attr in _HTTP and d.args
                and isinstance(d.args[0], ast.Constant)):
            return f"{d.func.attr.upper()} {d.args[0].value}"
    return ""


_TABLE = re.compile(r"CREATE\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?[\"'`\[]?(\w+)[\"'`\]]?\s*\((.*)",
                    re.I | re.S)
_NOT_A_COLUMN = {"primary", "foreign", "unique", "check", "constraint"}


def _tables(tree) -> list[str]:
    """`table books(id, title NOT NULL)` for each CREATE TABLE in a string."""
    lines = []
    for node in ast.walk(tree):
        if not (isinstance(node, ast.Constant) and isinstance(node.value, str)):
            continue
        for part in re.split(r"(?i)(?=\bCREATE\s+TABLE\b)", node.value):
            m = _TABLE.match(part)
            if not m:
                continue
            depth, items, item = 0, [], ""
            for c in m.group(2):
                if c == ")" and depth == 0:
                    break
                depth += {"(": 1, ")": -1}.get(c, 0)
                if c == "," and depth == 0:
                    items.append(item)
                    item = ""
                else:
                    item += c
            columns = []
            for text in items + [item]:
                words = re.sub(r"--[^\n]*", "", text).split()
                if not words or words[0].lower().split("(")[0] in _NOT_A_COLUMN:
                    continue
                needed = re.search(r"NOT\s+NULL", text, re.I) \
                    and not re.search(r"\bDEFAULT\b|PRIMARY\s+KEY", text, re.I)
                columns.append(words[0].strip("\"'`[]") + (" NOT NULL" if needed else ""))
            if columns:
                lines.append(_clip(f"table {m.group(1)}({', '.join(columns)})", 320))
    return lines


def _python(source: str, compact: bool) -> list[str]:
    tree = ast.parse(source)
    lines: list[str] = _tables(tree)
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            route = _route(node)
            # A handler is reached by its address; nobody calls it by name.
            lines.append(f"route {route}" if route else _signature(node, compact))
        elif isinstance(node, ast.ClassDef):
            bases = ", ".join(ast.unparse(b) for b in node.bases)
            fields, methods = [], []
            for item in node.body:
                if isinstance(item, ast.AnnAssign) and isinstance(item.target, ast.Name):
                    fields.append(item.target.id if compact else
                                  f"{item.target.id}: {_clip(ast.unparse(item.annotation), 40)}")
                elif (isinstance(item, ast.Assign) and len(item.targets) == 1
                      and isinstance(item.targets[0], ast.Name)
                      and not item.targets[0].id.startswith("__")
                      and item.targets[0].id != "model_config"):
                    value = item.value
                    fields.append(
                        f"{item.targets[0].id}={value.value!r}"
                        if isinstance(value, ast.Constant) and not compact
                        else item.targets[0].id)
                elif (isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef))
                      and (item.name == "__init__" or not item.name.startswith("_"))):
                    methods.append(item)
            head = f"class {node.name}({bases})" if bases else f"class {node.name}"
            lines.append(_clip(head + (": " + ", ".join(fields) if fields else ""),
                               170 if compact else 320))
            lines += ["    " + _signature(m, compact) for m in methods]
        elif isinstance(node, ast.Assign) and len(node.targets) == 1 \
                and isinstance(node.targets[0], ast.Name):
            name = node.targets[0].id
            if name.startswith("_"):
                continue
            lines.append(name if compact else
                         _clip(f"{name} = {ast.unparse(node.value)}", 90))
    return lines


_COMPONENT = re.compile(
    r"^(?P<export>export\s+(?:default\s+)?)?(?:async\s+)?"
    r"(?:function\s+(?P<fn>[A-Za-z_$][\w$]*)\s*(?=\()"
    r"|const\s+(?P<var>[A-Za-z_$][\w$]*)\s*=\s*(?:async\s*)?(?=\())", re.M)
_REQUEST = re.compile(rf"({CLIENT})\s*\.\s*"
                      r"(get|post|put|patch|del|delete)\s*(?=\()")


_NO_PROPS = "  # takes no props: one passed to it is ignored"


def _javascript(source: str) -> list[str]:
    masked = mask(source)
    lines = []
    for m in _COMPONENT.finditer(masked):
        found = args_at(source, masked, m.end())
        if found is None:
            continue
        params = _clip(source[m.end() + 1: found[1] - 1], 120)
        name = m.group("fn") or m.group("var")
        if m.group("var") and not masked[found[1]:].lstrip().startswith("=>"):
            continue
        what = " ".join((m.group("export") or "").split())
        lines.append(f"{what} {name}({params})".strip()
                     + (_NO_PROPS if not params and name[0].isupper() else ""))
    calls = []
    for m in _REQUEST.finditer(masked):
        found = args_at(source, masked, m.end())
        if found and found[0]:
            calls.append(f"{m.group(1)}.{m.group(2)}({_clip(found[0][0], 60)})")
    calls = list(dict.fromkeys(calls))
    if calls:
        lines.append("  sends these requests ITSELF: " + ", ".join(calls))
        if any(_NO_PROPS in line for line in lines) and any(
                ".get(" in c[:40] for c in calls):
            lines.append("  it loads its data when it first appears: to make it "
                         "load again, render it with a new `key`, e.g. "
                         "key={refreshKey}")
        if any(".get(" not in c[:40] for c in calls):
            lines.append("  so a file that uses it must NOT send them again; "
                         "its callback props only report that it is done")
    return lines


def outline(path: str, source: str, compact: bool = False) -> str:
    """One file's outline, or "" when there is nothing to say about it."""
    try:
        low = str(path).lower()
        if low.endswith(".py"):
            return "\n".join(_python(source, compact))
        if low.endswith(_JS_EXTS):
            return "\n".join(_javascript(source))
    except Exception:
        pass
    return ""


def import_line(path: str) -> str:
    """
    How another backend file imports this one, or "" when that is not fixed.

    Stated rather than left to the path: shown only `<build>/backend/x.py`,
    the model wrote `from <build>.backend.x import …` in 5 files of 2 test
    builds (2026-12-29). The old first-12-lines snippets had shown the flat
    form by example.
    """
    parts = str(path).replace("\\", "/").split("/")
    if len(parts) < 2 or parts[0] != "backend" or not parts[-1].endswith(".py") \
            or parts[-1] == "__init__.py":
        return ""
    module = ".".join(parts[1:-1] + [parts[-1][:-3]])
    return f"from {module} import …"


def context_for(files: list[tuple[str, str]], limit: int, header_lines: int = 12,
                recent: int = 3) -> str:
    """
    The "already written" section: every file by name, then what each offers.

    Never longer than `limit`, and never cut inside a line: a half signature
    is worse than none. The newest files are the ones the next file is built
    on, so when room is short the OLDEST lose detail first, then drop out and
    are named as not shown.
    """
    if not files:
        return ""
    head = "\n".join([f"Already written ({len(files)} files):"]
                     + [f"- {path}" for path, _ in files])
    note = ("\n\nWhat each file offers. Call these EXACT names with these "
            "parameters; a name not listed here does not exist:\n")
    room = limit - len(head) - len(note)
    blocks: list[str] = []
    hidden: list[str] = []
    for age, (path, source) in enumerate(reversed(files)):
        options = [outline(path, source), outline(path, source, compact=True)]
        if not options[0]:
            # A stylesheet, a page, or a file that does not parse yet.
            if age >= recent or not source.strip():
                continue
            options = ["(first lines)\n" + "\n".join(source.splitlines()[:header_lines])]
        for text in options:
            how = import_line(path)
            block = f"--- {path}{f'   [ {how} ]' if how else ''} ---\n{text}\n"
            if len(block) <= room:
                blocks.append(block)
                room -= len(block)
                break
        else:
            hidden.append(path)
    if not blocks:
        return head[:limit]
    text = head + note + "\n".join(reversed(blocks)).rstrip()
    if hidden:
        tail = "\n(no room to show: " + ", ".join(hidden) + ")"
        if len(text) + len(tail) <= limit:
            text += tail
    return text[:limit] if len(text) > limit else text
