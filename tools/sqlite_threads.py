"""
tools/sqlite_threads.py

Let a FastAPI app's sqlite3 connection be used from more than one thread.

FastAPI runs a plain `def` dependency on one worker thread and the handler that
receives its value on another. sqlite3 refuses a connection from a thread that
did not create it unless it was opened with `check_same_thread=False`, so

    def get_db():
        conn = sqlite3.connect(DB_PATH)
        try:
            yield conn
        finally:
            conn.close()

answers every request while they come one at a time (one idle worker is reused)
and fails as soon as two overlap. Measured 2026-12-29 on a delivered app: 100 of
100 requests succeeded alone, 59 of 100 returned a 500 two at a time. No probe
that sends one request at a time can see it.

The backend prompt already forbids this in capitals, and it shipped anyway, so
the flag is added here. Only connections that OUTLIVE the function opening them
are changed: yielded, returned, or stored on an object or a module. One that is
opened, used and closed inside a single function never changes thread.
"""
from __future__ import annotations

import ast
import re
from pathlib import Path

FLAG = "check_same_thread"
_FUNCTIONS = (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)


def _connect_names(tree: ast.AST) -> tuple[set[str], set[str]]:
    """(names bound to the sqlite3 module, names bound to its `connect`)."""
    modules, functions = set(), set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            modules |= {a.asname or a.name for a in node.names if a.name == "sqlite3"}
        elif isinstance(node, ast.ImportFrom) and node.module == "sqlite3" and not node.level:
            functions |= {a.asname or a.name for a in node.names if a.name == "connect"}
    return modules, functions


def _own_nodes(func: ast.AST):
    """The nodes of `func` itself, not of functions defined inside it."""
    stack = list(ast.iter_child_nodes(func))
    while stack:
        node = stack.pop()
        yield node
        if not isinstance(node, _FUNCTIONS):
            stack.extend(ast.iter_child_nodes(node))


def _outlives(call: ast.Call, parents: dict) -> bool:
    """True when the connection is still in use after its function moved on."""
    func = parents.get(call)
    while func is not None and not isinstance(func, _FUNCTIONS):
        func = parents.get(func)

    holder = parents.get(call)
    if isinstance(holder, ast.withitem):
        names = {holder.optional_vars.id} if isinstance(holder.optional_vars, ast.Name) else set()
    elif isinstance(holder, (ast.Assign, ast.AnnAssign)):
        targets = holder.targets if isinstance(holder, ast.Assign) else [holder.target]
        if any(isinstance(t, ast.Attribute) for t in targets):
            return True                      # self.conn = ..., app.state.db = ...
        names = {t.id for t in targets if isinstance(t, ast.Name)}
        if func is None:
            return True                      # a module-level connection
    elif isinstance(holder, (ast.Return, ast.Yield)) or isinstance(holder, ast.Lambda):
        return True
    else:
        return False
    if func is None:
        return False

    for node in _own_nodes(func):
        if isinstance(node, ast.Global) and names & set(node.names):
            return True
        if isinstance(node, (ast.Return, ast.Yield)) \
                and isinstance(node.value, ast.Name) and node.value.id in names:
            return True
        if isinstance(node, ast.Assign) and isinstance(node.value, ast.Name) \
                and node.value.id in names \
                and any(isinstance(t, ast.Attribute) for t in node.targets):
            return True
    return False


def _unsafe_calls(tree: ast.AST) -> list[ast.Call]:
    modules, functions = _connect_names(tree)
    if not modules and not functions:
        return []
    parents = {child: node for node in ast.walk(tree)
               for child in ast.iter_child_nodes(node)}
    found = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        f = node.func
        is_connect = (isinstance(f, ast.Name) and f.id in functions) or (
            isinstance(f, ast.Attribute) and f.attr == "connect"
            and isinstance(f.value, ast.Name) and f.value.id in modules)
        if not is_connect or not (node.args or node.keywords):
            continue
        # Already decided by the author, or not readable from here (`**options`,
        # or enough positional arguments to reach the flag).
        if any(k.arg in (FLAG, None) for k in node.keywords) or len(node.args) > 4 \
                or any(isinstance(a, ast.Starred) for a in node.args):
            continue
        if _outlives(node, parents):
            found.append(node)
    return found


def allow_other_threads(source: str) -> tuple[str, int]:
    """(source with the flag added, connections changed). Unchanged if unsure."""
    try:
        calls = _unsafe_calls(ast.parse(source))
    except (SyntaxError, ValueError, RecursionError):
        return source, 0
    if not calls:
        return source, 0

    # ast columns count UTF-8 bytes, and its lines end only where Python's do.
    lines = source.encode("utf-8").split(b"\n")
    ends = []
    for call in calls:
        last = max([*call.args, *(k.value for k in call.keywords)],
                   key=lambda n: (n.end_lineno, n.end_col_offset))
        ends.append((last.end_lineno - 1, last.end_col_offset))
    for row, col in sorted(ends, reverse=True):
        lines[row] = lines[row][:col] + b", " + FLAG.encode() + b"=False" + lines[row][col:]
    fixed = b"\n".join(lines).decode("utf-8")

    # Kept only when it reads back as the same program plus the flag. A
    # parenthesised last argument, for one, would put the text inside it.
    try:
        after = ast.parse(fixed)
    except (SyntaxError, ValueError):
        return source, 0
    added = 0
    for node in ast.walk(after):
        if isinstance(node, ast.Call):
            kept = [k for k in node.keywords if k.arg != FLAG]
            added += len(node.keywords) - len(kept)
            node.keywords = kept
    before = ast.parse(source)
    had = 0
    for node in ast.walk(before):
        if isinstance(node, ast.Call):
            kept = [k for k in node.keywords if k.arg != FLAG]
            had += len(node.keywords) - len(kept)
            node.keywords = kept
    if added - had != len(calls) or ast.dump(before) != ast.dump(after):
        return source, 0
    return fixed, len(calls)


def is_test_file(path: str | Path) -> bool:
    p = Path(path)
    return (p.name.startswith("test_") or p.name.endswith("_test.py")
            or p.name == "conftest.py" or "tests" in p.parts)


_PINNED = re.compile(r"connect\w*\.assert_(?:called|any|has)\w*\(\s*[^)\s]")


def pins_connect_call(test_source: str) -> bool:
    """
    Whether a test asserts the exact arguments of `connect(...)`, without the
    flag. Two saved builds do. Changing the call under a suite that is already
    shipped would fail it, and a refine is judged against that suite.
    """
    return FLAG not in test_source and bool(_PINNED.search(test_source))


def uses_fastapi(sources) -> bool:
    """Whether any of these file texts imports FastAPI."""
    for text in sources:
        if "fastapi" not in text:
            continue
        try:
            tree = ast.parse(text)
        except (SyntaxError, ValueError, RecursionError):
            continue
        for node in ast.walk(tree):
            names = [a.name for a in node.names] if isinstance(node, ast.Import) else \
                    [node.module or ""] if isinstance(node, ast.ImportFrom) else []
            if any(n.split(".")[0] == "fastapi" for n in names):
                return True
    return False
