"""
Required columns an INSERT leaves out.

`library_api_39c2782e` (2026-12-31) declared `joined_date` as NOT NULL and
inserted only name and email, so no member could ever be created. SQLite names
one missing column at a time, and both repair passes spent themselves on the
first one it named.

Two uses, both without an LLM:
  * `fill_required_columns` adds the column to the INSERT when its value is
    already decided: the default the model declares, or the current time for a
    column that records when the row was made.
  * `find_missing_required` and `required_note` name everything else.

It reads only what is settled in the source. A query built at run time, a
table declared twice or a project with triggers is left alone. Never raises.
"""
from __future__ import annotations

import ast
import logging
import re
from dataclasses import dataclass
from pathlib import Path

import config
from tools.file_writer import create_file
from tools.sql_schema_check import _iter_create_tables, _split_top_level

logger = logging.getLogger(__name__)

_FUNCS = (ast.FunctionDef, ast.AsyncFunctionDef)
_INSERT = re.compile(
    r"\s*INSERT\s+INTO\s+[\"'`\[]?(?P<table>\w+)[\"'`\]]?\s*\((?P<cols>[^()]*)\)"
    r"\s*VALUES\s*\((?P<vals>(?:[^()]|\([^()]*\))*)\)\s*(?P<rest>;|(?:RETURNING|ON\s+CONFLICT)\b.*)?\s*$",
    re.IGNORECASE | re.DOTALL)
_TABLE_LEVEL = {"PRIMARY", "FOREIGN", "UNIQUE", "CHECK", "CONSTRAINT", "KEY", "INDEX"}
#: A date that records the row being made. `due_date` or `birth_date` is the
#: user's to give, so any other name is reported and never filled in.
_MADE = re.compile(r"(created|added|joined|registered|updated|modified|recorded|inserted)"
                   r"(_?(at|on|date|time|datetime|timestamp))?"
                   r"|date_(created|added|joined|registered|updated|modified)|timestamp",
                   re.IGNORECASE)
_OUTPUT_CLASS = re.compile(r"(Read|Out|Output|Response|Result|InDB|Public|View|Detail)s?$")
_NOT_NULL = re.compile(r"NOT NULL constraint failed: (\w+)\.(\w+)")


@dataclass(frozen=True)
class Column:
    name: str
    type: str = ""
    required: bool = False      # NOT NULL, and the database has no value of its own
    default: str = ""           # SQL text for the default the model declares


@dataclass
class Missing:
    file: str
    line: int
    table: str
    columns: tuple
    function: str = "<module>"

    def __str__(self) -> str:
        names = ", ".join(f"`{c}`" for c in self.columns)
        return (f"The INSERT into `{self.table}` at {self.file}:{self.line} leaves out "
                f"{names}, which the table requires, so the row can never be saved. "
                f"Give it a value in the INSERT.")


def _name(node) -> str:
    return getattr(node, "id", None) or getattr(node, "attr", "") or ""


def _literal(value) -> str:
    if isinstance(value, bool):
        return str(int(value))
    if isinstance(value, (int, float)):
        return repr(value)
    if isinstance(value, str) and "?" not in value and ":" not in value and "%" not in value:
        return "'" + value.replace("'", "''") + "'"
    return ""


def _now(type_: str, name: str) -> str:
    kind = type_.upper()
    if kind.startswith(("DATETIME", "TIMESTAMP")):
        return "CURRENT_TIMESTAMP"
    if kind.startswith("DATE"):
        return "CURRENT_DATE"
    if kind.startswith(("TEXT", "STRING", "VARCHAR")):
        return "CURRENT_DATE" if "date" in name.lower() else "CURRENT_TIMESTAMP"
    return ""


def _ddl_columns(body: str) -> tuple:
    out = []
    for part in _split_top_level(body):
        words = part.split()
        first = words[0].strip('"\'`[]') if words else ""
        if not first or first.upper() in _TABLE_LEVEL:
            continue
        rest = " ".join(words[1:]).upper()
        out.append(Column(first, words[1] if len(words) > 1 else "",
                          bool(re.search(r"\bNOT NULL\b", rest))
                          and not re.search(r"\b(DEFAULT|PRIMARY KEY|GENERATED)\b", rest)))
    return tuple(out)


def _model_column(call: ast.Call, attr: str = "", annotation=None) -> Column | None:
    """`Column(...)` / `mapped_column(...)`, or None when it cannot be read."""
    if any(k.arg is None for k in call.keywords) or any(
            isinstance(a, ast.Starred) for a in call.args):
        return None
    args = list(call.args)
    name = attr
    if args and isinstance(args[0], ast.Constant) and isinstance(args[0].value, str):
        name = args.pop(0).value
    if not name:
        return None
    kw = {k.arg: k.value for k in call.keywords}
    given = kw.get("nullable")
    if given is not None and not isinstance(given, ast.Constant):
        return None
    if given is not None:
        nullable = bool(given.value)
    elif annotation is not None:                       # Mapped[str] is NOT NULL
        nullable = bool(re.search(r"Optional|None", ast.unparse(annotation)))
    else:
        nullable = True
    kind = next((_name(getattr(a, "func", a)) for a in args), "")
    default = ""
    if "default" in kw:
        d = kw["default"]
        if isinstance(d, ast.Constant):
            default = _literal(d.value)
        elif re.search(r"\b(now|utcnow|today|current_timestamp|current_date)\b", ast.unparse(d)):
            default = _now(kind, name)
    owned = "server_default" in kw or "primary_key" in kw or "Identity" in ast.unparse(call) \
        or "Computed" in ast.unparse(call)
    return Column(name, kind, not nullable and not owned, default)


def _model_tables(tree):
    """(table, columns or None) for each SQLAlchemy table in one file."""
    for n in ast.walk(tree):
        if isinstance(n, ast.Call) and _name(n.func) == "Table" and n.args \
                and isinstance(n.args[0], ast.Constant) and isinstance(n.args[0].value, str):
            cols = [_model_column(a) for a in n.args[1:]
                    if isinstance(a, ast.Call) and _name(a.func) == "Column"]
            yield n.args[0].value, None if None in cols else tuple(cols)
        elif isinstance(n, ast.ClassDef):
            table, cols = "", []
            for s in n.body:
                target = s.targets[0] if isinstance(s, ast.Assign) else getattr(s, "target", None)
                value = getattr(s, "value", None)
                if _name(target) == "__tablename__" and isinstance(value, ast.Constant):
                    table = value.value
                elif isinstance(value, ast.Call) and _name(value.func) in ("Column", "mapped_column"):
                    cols.append(_model_column(value, _name(target),
                                              getattr(s, "annotation", None)))
            if table and cols:
                yield table, None if None in cols else tuple(cols)


def _whole_strings(tree):
    """String constants that are a complete text: not part of an f-string, `+` or `%`."""
    part = {id(c) for n in ast.walk(tree) if isinstance(n, (ast.JoinedStr, ast.BinOp))
            for c in ast.walk(n)}
    part |= {id(n.func.value) for n in ast.walk(tree) if isinstance(n, ast.Call)
             and isinstance(n.func, ast.Attribute) and n.func.attr in ("format", "replace", "join")}
    return [n for n in ast.walk(tree) if isinstance(n, ast.Constant)
            and isinstance(n.value, str) and id(n) not in part]


class _Project:
    def __init__(self, root: str):
        from tools.failure_brief import _is_test, _project_files
        self.base = Path(config.OUTPUT_DIR)
        project = self.base / root
        self.sources = {p: p.read_text(encoding="utf-8")
                        for p in _project_files(project, (".py", ".sql"))
                        if not _is_test(p.relative_to(project).as_posix())}
        self.trees = {p: ast.parse(s) for p, s in self.sources.items() if p.suffix == ".py"}
        text = "\n".join(self.sources.values())
        self.uses_sql = "sqlite" in text and not re.search(r"CREATE\s+TRIGGER", text, re.I)
        self.parses_dates = "strptime" in text
        self.tables = self._tables()
        self.inputs = self._input_names()

    def _tables(self) -> dict:
        found: dict[str, set] = {}
        for p, source in self.sources.items():
            texts = [source] if p.suffix == ".sql" else [
                c.value for c in ast.walk(self.trees[p])
                if isinstance(c, ast.Constant) and isinstance(c.value, str)]
            for t in texts:
                t = re.sub(r"--[^\n]*", "", t)
                for name, body in _iter_create_tables(t):
                    found.setdefault(name.lower(), set()).add(_ddl_columns(body))
        for tree in self.trees.values():
            for name, cols in _model_tables(tree):
                found.setdefault(name.lower(), set()).add(cols)
        return {t: next(iter(c)) for t, c in found.items()
                if len(c) == 1 and None not in c}

    def _input_names(self) -> set:
        """Fields a request can carry: filling one in would hide what the user sent."""
        out = set()
        for tree in self.trees.values():
            for c in ast.walk(tree):
                if isinstance(c, ast.ClassDef) and not _OUTPUT_CLASS.search(c.name) \
                        and not any(_name(getattr(s, "value", None) and getattr(s.value, "func", None))
                                    in ("Column", "mapped_column") for s in c.body):
                    out |= {_name(s.target) for s in c.body if isinstance(s, ast.AnnAssign)}
        return out

    def inserts(self):
        """(path, constant, match, missing columns) for every INSERT that cannot succeed."""
        if not self.uses_sql:
            return
        for path, tree in self.trees.items():
            for c in _whole_strings(tree):
                m = _INSERT.match(c.value)
                cols = self.tables.get(m["table"].lower()) if m else None
                if not cols:
                    continue
                given = [x.strip().strip('"\'`[]').lower() for x in m["cols"].split(",")]
                if len(given) != len(_split_top_level(m["vals"])):
                    continue
                missing = [k for k in cols if k.required and k.name.lower() not in given]
                if missing:
                    yield path, c, m, missing

    def function(self, path: Path, constant):
        return next((f for f in ast.walk(self.trees[path]) if isinstance(f, _FUNCS)
                     and f.lineno <= constant.lineno <= f.end_lineno), None)

    def value(self, column: Column, path: Path, constant) -> str:
        """The SQL for a value that is already decided, or ""."""
        func = self.function(path, constant)
        if func is not None and re.search(rf"\b{re.escape(column.name)}\s*(=|:)|\.{re.escape(column.name)}\b",
                                          ast.get_source_segment(self.sources[path], func) or ""):
            return ""                                  # the handler has one and drops it
        if column.name in self.inputs:
            return ""
        value = column.default or (
            _now(column.type, column.name) if _MADE.fullmatch(column.name) else "")
        return "" if value.startswith("CURRENT") and self.parses_dates else value


def find_missing_required(root: str) -> list[Missing]:
    """Every INSERT that omits a required column."""
    try:
        p = _Project(root)
        return [Missing(path.relative_to(p.base).as_posix(), c.lineno, m["table"],
                        tuple(k.name for k in missing), getattr(p.function(path, c), "name", "<module>"))
                for path, c, m, missing in p.inserts()]
    except Exception as e:
        logger.info(f"  🗄️  Required-column check skipped: {type(e).__name__}: {e}")
        return []


def required_note(root: str, error: str) -> str:
    """For a NOT NULL error: every column the table requires, not only the first."""
    hit = _NOT_NULL.search(error or "")
    if not hit:
        return ""
    try:
        cols = _Project(root).tables.get(hit.group(1).lower()) or ()
    except Exception:
        return ""
    need = [c.name for c in cols if c.required]
    if not need:
        return ""
    return (f" SQLite names one column at a time. Every INSERT into `{hit.group(1)}` has to "
            f"give a value that is not NULL for: {', '.join(need)}. If the request may leave "
            f"one of them out, make it required in the request model or give it a value here.")


def fill_required_columns(root: str) -> list[str]:
    """Add the columns whose value is decided. Returns the changed files."""
    changed = []
    try:
        p = _Project(root)
        edits: dict[Path, list] = {}
        for path, c, m, missing in p.inserts():
            extra = [(k.name, p.value(k, path, c)) for k in missing]
            if any(not v for _n, v in extra):
                continue                               # half a repair still fails
            edits.setdefault(path, []).append((c, m, extra))
        for path, items in edits.items():
            source, done = p.sources[path], []
            for c, m, extra in sorted(items, key=lambda i: -i[0].lineno):
                segment = ast.get_source_segment(source, c) or ""
                if source.count(segment) != 1:
                    continue
                new = segment
                for text, add in ((m["vals"], [v for _n, v in extra]),
                                  (m["cols"], [n for n, _v in extra])):
                    if new.count(f"({text})") != 1:
                        break
                    new = new.replace(f"({text})", f"({text.rstrip()}, {', '.join(add)})")
                else:
                    # A quote in a value could end the string early, so read it back.
                    try:
                        back = _INSERT.match(ast.literal_eval(f"({new})"))
                    except (SyntaxError, ValueError):
                        continue
                    if not back or not back["vals"].endswith(extra[-1][1]):
                        continue
                    source = source.replace(segment, new)
                    done.append((m["table"], [n for n, _v in extra]))
            if not done:
                continue
            ast.parse(source)
            rel = path.relative_to(p.base).as_posix()
            create_file(rel, source)
            changed.append(rel)
            for table, names in done:
                logger.info(f"  🗄️  [{rel}] The INSERT into {table} left out the required "
                            f"{', '.join(names)}; added")
    except Exception as e:
        logger.info(f"  🗄️  Required-column repair skipped: {type(e).__name__}: {e}")
    return changed
