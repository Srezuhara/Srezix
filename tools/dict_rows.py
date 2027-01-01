"""
Read the first value of a row that is a dictionary.

`library_api_5d2b73a9` (2026-12-31) made every row a dict and then took the new
id with `conn.execute("SELECT last_insert_rowid()").fetchone()[0]`. A dict has
no key 0, so creating a book, a member or a loan saved the record and answered
500. `fetchone()[0]` becomes `list(fetchone().values())[0]`, the same value.

Only where the connection is provably given a function that returns a dict; an
`sqlite3.Row` or a plain tuple does accept a number. No LLM, never raises.
"""
from __future__ import annotations

import ast
import logging
from pathlib import Path

import config
from tools.file_writer import create_file

logger = logging.getLogger(__name__)

_FUNCS = (ast.FunctionDef, ast.AsyncFunctionDef)


def _name(node) -> str:
    return getattr(node, "id", None) or getattr(node, "attr", "") or ""


def _is_dict(node) -> bool:
    return isinstance(node, (ast.DictComp, ast.Dict)) or (
        isinstance(node, ast.Call) and getattr(node.func, "id", "") == "dict")


def _factories(trees) -> set[str]:
    """Functions whose every return is a dict. A name defined twice is not used."""
    seen, good = {}, set()
    for tree in trees:
        for f in ast.walk(tree):
            if isinstance(f, _FUNCS):
                seen[f.name] = seen.get(f.name, 0) + 1
                returns = [n for n in ast.walk(f) if isinstance(n, ast.Return)]
                if returns and all(_is_dict(r.value) for r in returns) \
                        and len(f.args.args) == 2:
                    good.add(f.name)
    return {n for n in good if seen[n] == 1}


def _dict_connections(func, factories: set[str]) -> set[str]:
    """Local names whose row_factory is set here, and only to a dict factory."""
    dicts, other = set(), set()
    for n in ast.walk(func):
        if isinstance(n, ast.Assign):
            for t in n.targets:
                if isinstance(t, ast.Attribute) and t.attr == "row_factory" \
                        and isinstance(t.value, ast.Name):
                    ok = _name(n.value) in factories or (
                        isinstance(n.value, ast.Lambda) and _is_dict(n.value.body))
                    # Only a statement every path runs: not inside an `if`.
                    (dicts if ok else other).add(t.value.id)
        elif isinstance(n, ast.If):
            other |= {t.value.id for s in ast.walk(n) if isinstance(s, ast.Assign)
                      for t in s.targets if isinstance(t, ast.Attribute)
                      and t.attr == "row_factory" and isinstance(t.value, ast.Name)}
    return dicts - other


def _root(node) -> str:
    """`conn` for `conn.execute(...)` and `conn.cursor().execute(...)`."""
    while True:
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            node = node.func.value
        else:
            return node.id if isinstance(node, ast.Name) else ""


def rewrite(source: str, factories: set[str]) -> tuple[str, int]:
    tree = ast.parse(source)
    spots = {}
    for f in ast.walk(tree):
        if not isinstance(f, _FUNCS):
            continue
        rows = _dict_connections(f, factories)
        rows |= {t.id for n in ast.walk(f) if isinstance(n, ast.Assign)
                 and isinstance(n.value, ast.Call)
                 and _name(n.value.func) in ("cursor", "execute")
                 and _root(n.value) in rows
                 for t in n.targets if isinstance(t, ast.Name)}
        for n in ast.walk(f):
            if isinstance(n, ast.Subscript) and isinstance(n.ctx, ast.Load) \
                    and isinstance(n.slice, ast.Constant) and type(n.slice.value) is int \
                    and isinstance(n.value, ast.Call) \
                    and _name(n.value.func) == "fetchone" and _root(n.value) in rows:
                v = n.value
                spots[(v.lineno, v.col_offset)] = (v.end_lineno, v.end_col_offset)
    lines = source.encode("utf-8").splitlines(keepends=True)
    for (l1, c1), (l2, c2) in sorted(spots.items(), reverse=True):
        lines[l2 - 1] = lines[l2 - 1][:c2] + b".values())" + lines[l2 - 1][c2:]
        lines[l1 - 1] = lines[l1 - 1][:c1] + b"list(" + lines[l1 - 1][c1:]
    text = b"".join(lines).decode("utf-8")
    ast.parse(text)
    return text, len(spots)


def fix_dict_row_index(root: str) -> list[str]:
    """Repair every such read. Returns the changed files, relative to OUTPUT_DIR."""
    changed = []
    try:
        from tools.failure_brief import _is_test, _project_files
        base = Path(config.OUTPUT_DIR)
        project = base / root
        sources = {p: p.read_text(encoding="utf-8")
                   for p in _project_files(project, (".py",))
                   if not _is_test(p.relative_to(project).as_posix())}
        factories = _factories([ast.parse(s) for s in sources.values()])
        for path, source in sources.items():
            text, n = rewrite(source, factories)
            if n:
                rel = path.relative_to(base).as_posix()
                create_file(rel, text)
                changed.append(rel)
                logger.info(f"  🧾 [{rel}] {n} row read(s) by number on dictionary "
                            f"rows, now read by value")
    except Exception as e:
        logger.info(f"  🧾 Dictionary-row check skipped: {type(e).__name__}: {e}")
    return changed
