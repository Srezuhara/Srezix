"""
Call the function that creates the tables, when the app forgot to.

`library_api_5d2b73a9` (2026-12-31) defined a correct `init_db(conn)` in
models.py and never called it, so every request answered "no such table". Both
repair passes rewrote routes.py, the file the traceback names, which was right
all along. The missing line needs no model: it is one call, added here to the
end of the module that defines the function.

It acts only when there is one possible answer, and otherwise leaves the
project alone. No LLM, never raises.
"""
from __future__ import annotations

import ast
import logging
import re
from pathlib import Path

import config
from tools.file_writer import create_file

logger = logging.getLogger(__name__)

_DDL = re.compile(
    r"CREATE\s+TABLE\s+(IF\s+NOT\s+EXISTS\s+)?[\"'`\[]?(\w+)[\"'`\]]?\s*\(", re.IGNORECASE)
#: Statements that must not run again on every start.
_NOT_REPEATABLE = re.compile(r"\b(DROP|DELETE|INSERT|REPLACE|TRUNCATE)\b", re.IGNORECASE)
_FUNCS = (ast.FunctionDef, ast.AsyncFunctionDef)
_MARK = "# Create the tables when the app starts, before the first request."


def _name(node) -> str:
    return getattr(node, "id", None) or getattr(node, "attr", "") or ""


def _strings(node):
    """String constants below `node`, docstrings excluded."""
    docs = set()
    for n in ast.walk(node):
        body = getattr(n, "body", None)
        if isinstance(body, list) and body and isinstance(body[0], ast.Expr) \
                and isinstance(body[0].value, ast.Constant):
            docs.add(id(body[0].value))
    return [n.value for n in ast.walk(node)
            if isinstance(n, ast.Constant) and isinstance(n.value, str)
            and id(n) not in docs]


def _uses(node) -> set[str]:
    """Names read below `node`. An import alone is not a use."""
    return {_name(n) for n in ast.walk(node) if isinstance(n, (ast.Name, ast.Attribute))}


class _Module:
    def __init__(self, path: Path, source: str):
        self.path, self.source, self.tree = path, source, ast.parse(source)
        self.top = {n.name: n for n in self.tree.body if isinstance(n, _FUNCS)}
        self.imports = set()
        for n in ast.walk(self.tree):
            if isinstance(n, ast.Import):
                self.imports |= {a.name.split(".")[-1] for a in n.names}
            elif isinstance(n, ast.ImportFrom):
                self.imports |= {(n.module or "").split(".")[-1]} | {a.name for a in n.names}


def _load(project: Path) -> list[_Module]:
    from tools.failure_brief import _is_test, _project_files
    return [_Module(p, p.read_text(encoding="utf-8"))
            for p in _project_files(project, (".py",))
            if not _is_test(p.relative_to(project).as_posix())]


def _reaches(modules: list[_Module], start: _Module) -> set[Path]:
    """Every module `start` imports, directly or not, itself included."""
    seen, todo = set(), [start]
    while todo:
        m = todo.pop()
        if m.path not in seen:
            seen.add(m.path)
            todo += [o for o in modules if o.path.stem in m.imports]
    return seen


def _required(func) -> int:
    a = func.args
    return (len(a.posonlyargs) + len(a.args) - len(a.defaults)
            + sum(d is None for d in a.kw_defaults))


def _connects(node) -> bool:
    return any(isinstance(n, ast.Call) and _name(n.func) == "connect"
               for n in ast.walk(node))


def _opener(module: _Module):
    """(name, is a context manager) of the one function here that opens a connection."""
    found = []
    for f in module.top.values():
        if isinstance(f, ast.AsyncFunctionDef) or _required(f) or not _connects(f):
            continue
        yields = any(isinstance(n, (ast.Yield, ast.YieldFrom)) for n in ast.walk(f))
        decorators = [_name(d) for d in f.decorator_list]
        if not yields and not decorators \
                and any(isinstance(n, ast.Return) and n.value for n in ast.walk(f)):
            found.append((f.name, False))
        elif yields and decorators == ["contextmanager"]:
            found.append((f.name, True))
    plain = [f for f in found if not f[1]]
    if len(plain) == 1:
        return plain[0]
    return found[0] if len(found) == 1 else None


def _find(modules: list[_Module]):
    """(module, function) that creates tables and never runs, or None."""
    entry = [m for m in modules if any(
        isinstance(n, ast.Call) and _name(n.func) in ("FastAPI", "Flask")
        for n in ast.walk(m.tree))]
    if len(entry) != 1:
        return None

    # Statements kept in a constant (`SCHEMA = "CREATE TABLE ..."`).
    constants: dict[str, list[str]] = {}
    for m in modules:
        for n in m.tree.body:
            if isinstance(n, ast.Assign) and any(_DDL.search(s) for s in _strings(n.value)):
                for t in n.targets:
                    constants[_name(t)] = _strings(n.value)

    def sql(node) -> list[str]:
        return _strings(node) + [s for c in _uses(node) & constants.keys()
                                 for s in constants[c]]

    def tables(node) -> set[str]:
        made = {t.lower() for s in sql(node) for _, t in _DDL.findall(s)}
        if any(isinstance(n, ast.Call) and (
                _name(n.func) == "create_all"
                or (_name(n.func) == "create" and "__table__" in _uses(n.func)))
               for n in ast.walk(node)):
            made.add("*")
        return made

    # Every function, methods included, and the code that runs on import.
    functions, on_import = [], []
    for m in modules:
        owner = {id(f): c.name for c in ast.walk(m.tree) if isinstance(c, ast.ClassDef)
                 for f in c.body if isinstance(f, _FUNCS)}
        for f in ast.walk(m.tree):
            if isinstance(f, _FUNCS):
                functions.append((m, f, owner[id(f)] if f.name == "__init__"
                                  and id(f) in owner else f.name))
        for n in m.tree.body:
            constant = isinstance(n, ast.Assign) and any(
                _name(t) in constants for t in n.targets)
            if not isinstance(n, _FUNCS + (ast.ClassDef,)) and not constant:
                on_import.append(n)
            elif isinstance(n, ast.ClassDef):
                on_import += [s for s in n.body if not isinstance(s, _FUNCS)]

    # What runs: import-time code, decorated functions, and all they name.
    running = set().union(set(), *map(_uses, on_import))
    alive = {id(f) for _, f, called in functions if f.decorator_list}
    while True:
        for _, f, _called in functions:
            if id(f) in alive:
                running |= _uses(f)
        more = {id(f) for _, f, called in functions if called in running} - alive
        if not more:
            break
        alive |= more
    made = set().union(set(), *map(tables, on_import),
                       *(tables(f) for _, f, _c in functions if id(f) in alive))
    if "*" in made:
        return None

    candidates = []
    for m in modules:
        for f in m.top.values():
            if id(f) in alive:
                continue
            # The function with the helpers it calls.
            reach, todo = [], [f]
            while todo:
                g = todo.pop()
                if g not in reach:
                    reach.append(g)
                    todo += [h for _, h, called in functions if called in _uses(g)]
            creates = set().union(*map(tables, reach))
            if creates - made:
                candidates.append((m, f, reach))
    # A helper of another candidate is not an answer of its own.
    candidates = [c for c in candidates
                  if not any(c[1] in o[2] for o in candidates if o is not c)]
    if len(candidates) != 1:
        return None

    module, func, reach = candidates[0]
    stems = {m.path.stem for m in modules}
    for g in reach:
        text = sql(g)
        if any(isinstance(n, (ast.Yield, ast.YieldFrom, ast.Await)) for n in ast.walk(g)) \
                or any(_NOT_REPEATABLE.search(s) for s in text) \
                or any(not guard for s in text for guard, _t in _DDL.findall(s)):
            return None
        for n in ast.walk(g):            # importing a half-loaded module can fail
            if isinstance(n, ast.ImportFrom) and (n.module or "").split(".")[-1] in stems:
                return None
            if isinstance(n, ast.Import) and any(
                    a.name.split(".")[-1] in stems for a in n.names):
                return None
    if (isinstance(func, ast.AsyncFunctionDef) or func.decorator_list
            or any(isinstance(n, ast.Return) and n.value is not None
                   for n in ast.walk(func))
            or module.path not in _reaches(modules, entry[0])):
        return None
    return module, func


def _call(modules: list[_Module], module: _Module, func) -> str | None:
    """The code that runs `func`, or None when it is not clear how."""
    needs = _required(func)
    if needs == 0:
        return f"{func.name}()\n"
    first = (func.args.posonlyargs + func.args.args)[:1]
    if needs != 1 or not first or not re.search(
            r"conn|\bdb\b", first[0].arg + " " + ast.unparse(first[0]), re.IGNORECASE) \
            or "Session" in ast.unparse(first[0]):
        return None
    head, opener = "", _opener(module)
    if opener is None:
        # Opened next door. Only when that is the one place that connects:
        # with two, the tables could land in a file no request reads.
        others = [m for m in modules if m is not module and _connects(m.tree)]
        if _connects(module.tree) or len(others) != 1 \
                or others[0].path.parent != module.path.parent \
                or module.path in _reaches(modules, others[0]):
            return None
        opener = _opener(others[0])
        if opener is None:
            return None
        head = f"from {others[0].path.stem} import {opener[0]}\n"
    name, managed = opener
    if managed:
        return f"{head}with {name}() as _conn:\n    {func.name}(_conn)\n"
    return (f"{head}_conn = {name}()\ntry:\n    {func.name}(_conn)\n"
            f"finally:\n    _conn.close()\n")


def add_missing_table_call(root: str) -> list[str]:
    """Add the one missing call. Returns the changed file, relative to OUTPUT_DIR."""
    try:
        base = Path(config.OUTPUT_DIR)
        modules = _load(base / root)
        found = _find(modules)
        if not found:
            return []
        module, func = found
        call = _call(modules, module, func)
        if not call:
            return []
        lines = module.source.splitlines(keepends=True)
        at = next((n.lineno - 1 for n in module.tree.body if isinstance(n, ast.If)
                   and "__name__" in _uses(n.test)), len(lines))
        before, after = "".join(lines[:at]).rstrip(), "".join(lines[at:])
        text = f"{before}\n\n\n{_MARK}\n{call}" + (f"\n\n{after}" if after else "")
        ast.parse(text)
        rel = module.path.relative_to(base).as_posix()
        create_file(rel, text)
        logger.info(f"  🗄️  [{rel}] Added the missing call to {func.name}(): "
                    f"nothing created the tables")
        return [rel]
    except Exception as e:
        logger.info(f"  🗄️  Table-creation check skipped: {type(e).__name__}: {e}")
        return []
