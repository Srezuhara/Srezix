"""
Write the table class an app queries but never defined.

`expense_tracker_d2262d2f` (2027-01-01) set SQLAlchemy up and then queried its
pydantic class, `db.query(ExpenseBase)`, so every route answered 500. Both
repair passes rewrote routes.py; the table belongs next to the pydantic class,
which already names every field and its type. No model is needed to copy them.

It acts only when the fields settle the table, and otherwise leaves the
project alone; `table_note` then tells the repair what is wrong. Never raises.
"""
from __future__ import annotations

import ast
import logging
import re
from dataclasses import dataclass, field
from pathlib import Path

import config
from tools.file_writer import create_file
from tools.required_columns import _MADE
from tools.start_tables import _load, _name, _reaches

logger = logging.getLogger(__name__)

_FUNCS = (ast.FunctionDef, ast.AsyncFunctionDef)
_SUFFIX = re.compile(r"(Base|Create|Read|Out|Output|Response|InDB|Update|Schema|Public|Detail|In|Input)$")
_TYPES = {"int": "Integer", "str": "String", "float": "Float", "bool": "Boolean",
          "datetime": "DateTime", "date": "Date", "time": "Time",
          "Decimal": "Numeric", "EmailStr": "String"}
#: `select(X)` and friends are called by name, `db.query(X)` on a session.
_BY_NAME = {"select", "update", "delete", "insert"}
_ON_SESSION = {"query", "get"}
_SESSION = re.compile(r"db|session", re.IGNORECASE)
_SECRET = re.compile(r"password|secret|token", re.IGNORECASE)


class _Unclear(Exception):
    """The project does not settle the answer."""


@dataclass
class _Project:
    modules: list
    classes: dict = field(default_factory=dict)     # name -> (module, ClassDef)
    pydantic: set = field(default_factory=set)
    uses: list = field(default_factory=list)        # (module, node, class name)


def _stem(name: str) -> str:
    while (short := _SUFFIX.sub("", name)) and short != name:
        name = short
    return name


def _references(module, project: _Project) -> dict:
    """{id(node): class name} for each mention of a pydantic class in `module`."""
    direct, through = {}, set()
    for name in project.pydantic:
        if project.classes[name][0] is module:
            direct[name] = name
    homes = {project.classes[n][0].path.stem for n in project.pydantic}
    for n in ast.walk(module.tree):
        if isinstance(n, ast.ImportFrom):
            source = (n.module or "").split(".")[-1]
            for a in n.names:
                if a.name in project.pydantic and source == project.classes[a.name][0].path.stem:
                    direct[a.asname or a.name] = a.name
                elif a.name in homes:
                    through.add(a.asname or a.name)
        elif isinstance(n, ast.Import):
            through |= {a.asname or a.name for a in n.names if a.name in homes}
    out = {}
    for n in ast.walk(module.tree):
        if isinstance(n, ast.Name) and n.id in direct:
            out[id(n)] = direct[n.id]
        elif isinstance(n, ast.Attribute) and isinstance(n.value, ast.Name) \
                and n.value.id in through and n.attr in project.pydantic:
            out[id(n)] = n.attr
    return out


def _is_query(call) -> bool:
    if not isinstance(call, ast.Call) or not call.args:
        return False
    if isinstance(call.func, ast.Name):
        return call.func.id in _BY_NAME
    return (isinstance(call.func, ast.Attribute) and call.func.attr in _ON_SESSION
            and bool(_SESSION.search(ast.unparse(call.func.value))))


def _read(root: str) -> _Project:
    """The project, with every place that treats a pydantic class as a table."""
    project = _Project(_load(Path(config.OUTPUT_DIR) / root))
    twice, bases = set(), {}
    for m in project.modules:
        for c in m.tree.body:
            if isinstance(c, ast.ClassDef):
                (twice.add(c.name) if c.name in project.classes else None)
                project.classes[c.name] = (m, c)
                bases[c.name] = {_name(b) for b in c.bases}
    grown = {"BaseModel"}
    while more := {n for n, b in bases.items() if b & grown} - grown:
        grown |= more
    project.pydantic = (grown & project.classes.keys()) - twice
    for m in project.modules:
        names = _references(m, project)
        for call in ast.walk(m.tree):
            if _is_query(call):
                for a in call.args:
                    target = a if id(a) in names else getattr(a, "value", None)
                    if id(target) in names:
                        project.uses.append((m, target, names[id(target)]))
    return project


def _fields(project: _Project, name: str) -> dict:
    """{field: (annotation, default or None)}, inherited ones first."""
    out = {}
    _m, node = project.classes[name]
    for b in node.bases:
        if _name(b) in project.pydantic:
            out |= _fields(project, _name(b))
    for s in node.body:
        if isinstance(s, ast.AnnAssign) and isinstance(s.target, ast.Name) \
                and s.target.id != "model_config" and "ClassVar" not in ast.unparse(s.annotation):
            out[s.target.id] = (s.annotation, s.value)
    return out


def _type(annotation) -> tuple[str, bool]:
    """(SQLAlchemy type, may be None)."""
    node, optional = annotation, False
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        node = ast.parse(node.value, mode="eval").body
    if isinstance(node, ast.Subscript) and _name(node.value) == "Optional":
        node, optional = node.slice, True
    elif isinstance(node, ast.BinOp) and isinstance(node.op, ast.BitOr):
        sides = [s for s in (node.left, node.right)
                 if not (isinstance(s, ast.Constant) and s.value is None)]
        if len(sides) == 1:
            node, optional = sides[0], True
    kind = _TYPES.get(_name(node)) if isinstance(node, (ast.Name, ast.Attribute)) else None
    if not kind:
        raise _Unclear(f"no column type for `{ast.unparse(annotation)}`")
    return kind, optional


def _default(value):
    """(has a default, its source when it is a plain literal)."""
    if isinstance(value, ast.Call) and _name(value.func) == "Field":
        given = {k.arg: k.value for k in value.keywords}
        if "default_factory" in given:
            return True, ""
        value = value.args[0] if value.args else given.get("default")
    if value is None or (isinstance(value, ast.Constant) and value.value is Ellipsis):
        return False, ""
    plain = isinstance(value, ast.Constant) and value.value is not None
    return True, ast.unparse(value) if plain else ""


def _columns(project: _Project, stem: str) -> dict:
    """{column: source of its Column(...)}"""
    family = [n for n in project.pydantic if _stem(n) == stem and not n.endswith("Update")]
    taken_in = [n for n in family if re.search(r"(Base|Create|In|Input)$", n)] or family
    given: dict = {}
    for n in sorted(taken_in, key=lambda n: n.endswith("Create")):
        given |= _fields(project, n)
    shown: dict = {}
    for n in sorted(family):
        shown |= _fields(project, n)
    out = {"id": "Column(Integer, primary_key=True, index=True)"}
    for name, (annotation, value) in (shown | given).items():
        kind, optional = _type(annotation)
        if name == "id":
            if kind != "Integer":
                raise _Unclear("the id is not a number")
            continue
        if _SECRET.search(name):
            raise _Unclear(f"`{name}` must not be stored as it is given")
        has, literal = _default(value)
        extra = f", default={literal}" if literal else ""
        if name not in given and not optional and not literal:
            # Shown to the user and never given, so the app has to supply it.
            if not _MADE.fullmatch(name) or kind not in ("DateTime", "Date"):
                raise _Unclear(f"nothing says where `{name}` comes from")
            extra = ", default=func.now()" if kind == "DateTime" else ", default=func.current_date()"
        out[name] = f"Column({kind}{extra}, nullable={optional})"
    return out


def _base(project: _Project) -> tuple:
    """(module, name) of the one declarative base."""
    found = []
    for m in project.modules:
        for s in m.tree.body:
            if isinstance(s, ast.Assign) and isinstance(s.value, ast.Call) \
                    and _name(s.value.func) == "declarative_base":
                found.append((m, _name(s.targets[0])))
            elif isinstance(s, ast.ClassDef) and "DeclarativeBase" in map(_name, s.bases):
                found.append((m, s.name))
    if len(found) != 1:
        raise _Unclear(f"{len(found)} declarative bases")
    return found[0]


def _mapped(project: _Project) -> list:
    return [(n, next((ast.literal_eval(s.value) for s in c.body if isinstance(s, ast.Assign)
                      and _name(s.targets[0]) == "__tablename__"
                      and isinstance(s.value, ast.Constant)), ""))
            for n, (_m, c) in project.classes.items()
            if any(isinstance(s, ast.Assign) and _name(s.targets[0]) in
                   ("__tablename__", "__table__") for s in c.body)]


def _check_created(project: _Project, home, line: int) -> None:
    """The tables are made by `create_all`, after the class added at `line`."""
    calls = 0
    for m in project.modules:
        if re.search(r"CREATE\s+TABLE", m.source, re.IGNORECASE):
            raise _Unclear("tables are written in SQL")
        for s in m.tree.body:
            here = any(isinstance(n, ast.Call) and _name(n.func) == "create_all"
                       for n in ast.walk(s))
            calls += here
            if here and not isinstance(s, _FUNCS) and (
                    s.lineno <= line if m is home
                    else home.path not in _reaches(project.modules, m)):
                raise _Unclear("the tables are created before the class exists")
    if not calls:
        raise _Unclear("nothing creates the tables")


def _base_import(project: _Project, home, base_module, base: str) -> str:
    """How `home` can import the base, spelled as its neighbours spell it."""
    if home is base_module:
        return ""
    if home.path in _reaches(project.modules, base_module):
        raise _Unclear("importing the base would be circular")
    for m in project.modules:
        if m.path.parent != home.path.parent:
            continue
        for n in ast.walk(m.tree):
            if isinstance(n, ast.ImportFrom) and n.module \
                    and n.module.split(".")[-1] == base_module.path.stem:
                return f"from {'.' * n.level}{n.module} import {base}\n"
    raise _Unclear("no neighbour shows how to import the base")


def _table_source(project: _Project, home, stem: str, row: str, line: int) -> tuple:
    """(the class as text, its columns)"""
    base_module, base = _base(project)
    _check_created(project, home, line)
    if home is base_module and not any(
            s.lineno <= line and base in (getattr(s, "name", ""),
                                          *map(_name, getattr(s, "targets", ())))
            for s in home.tree.body):
        raise _Unclear("the base is defined after the class")
    table = re.sub(r"(?<!^)(?=[A-Z])", "_", stem).lower()
    table += "" if table.endswith("s") else "s"
    for name, other in _mapped(project):
        if stem.lower() in name.lower() or other == table:
            raise _Unclear(f"`{name}` may already be the table")
    if row in project.classes:
        raise _Unclear(f"`{row}` is taken")
    columns = _columns(project, stem)
    needed = sorted({"Column"} | {t for t in {*_TYPES.values(), "func"}
                                  if any(re.search(rf"\b{t}\b", c) for c in columns.values())})
    bound = {a.asname or a.name for n in ast.walk(home.tree)
             if isinstance(n, (ast.Import, ast.ImportFrom)) for a in n.names
             if getattr(n, "module", "") != "sqlalchemy"} | project.classes.keys()
    if bound & set(needed):
        raise _Unclear("a name the table needs means something else here")
    return (f"\n\n\n# The database table. The classes above only check the data.\n"
            f"from sqlalchemy import {', '.join(needed)}\n"
            f"{_base_import(project, home, base_module, base)}\n\n"
            f"class {row}({base}):\n    __tablename__ = \"{table}\"\n\n"
            + "".join(f"    {n} = {c}\n" for n, c in columns.items())), columns


def _edits(project: _Project, module, stem: str, row: str, columns: dict) -> list:
    """[(node, new text)] for the mentions that mean the table, and the imports."""
    names = {k: v for k, v in _references(module, project).items() if _stem(v) == stem}
    table, changed = {id(n) for m, n, c in project.uses if m is module and _stem(c) == stem}, []
    parents = {id(c): p for p in ast.walk(module.tree) for c in ast.iter_child_nodes(p)}
    made = {}
    for f in ast.walk(module.tree):
        if not isinstance(f, _FUNCS):
            continue
        saved = [a for c in ast.walk(f) if isinstance(c, ast.Call)
                 and isinstance(c.func, ast.Attribute) and c.func.attr == "add"
                 and _SESSION.search(ast.unparse(c.func.value)) for a in c.args]
        kept = {a.id for a in saved if isinstance(a, ast.Name)}
        values = [a for a in saved if isinstance(a, ast.Call)] + [
            s.value for s in ast.walk(f) if isinstance(s, (ast.Assign, ast.AnnAssign))
            and {_name(t) for t in getattr(s, "targets", None) or [s.target]} & kept]
        made.update({id(v.func): v for v in values if isinstance(v, ast.Call)})
    for n in ast.walk(module.tree):
        if id(n) not in names:
            continue
        parent = parents.get(id(n))
        column = isinstance(parent, ast.Attribute) and parent.attr in columns
        if id(n) in made and any(k.arg and k.arg not in columns for k in made[id(n)].keywords):
            raise _Unclear("a saved row is given a field the class does not have")
        if id(n) in table and isinstance(parent, ast.Attribute) and not column:
            raise _Unclear(f"`{parent.attr}` is not a field of the class")
        if id(n) in table or id(n) in made or column:
            changed.append((n, row if isinstance(n, ast.Name) else f"{_name(n.value)}.{row}"))
    return changed


def _loosen(module, rows: set) -> list:
    """A `Dict[str, Any]` response cannot carry a table row; no model at all can.

    Seen only behind the missing table, so only handlers that touch it change.
    """
    out = []
    for f in ast.walk(module.tree):
        if not isinstance(f, _FUNCS) or not any(id(n) in rows for n in ast.walk(f)):
            continue
        for d in f.decorator_list:
            if not isinstance(d, ast.Call) or not isinstance(d.func, ast.Attribute):
                continue
            model = next((k.value for k in d.keywords if k.arg == "response_model"), None)
            said = model if model is not None else f.returns
            if said is None or not re.search(r"\bAny\b|^dict$|^Dict$", ast.unparse(said)):
                continue
            if model is not None:
                out.append((model, "None"))
            elif d.args:
                last = (d.args + [k.value for k in d.keywords])[-1]
                out.append((last, ast.unparse(last) + ", response_model=None"))
    return out


def _apply(module, edits: list, row: str, family: set, added=None) -> str:
    lines = module.source.splitlines(keepends=True)
    starts = [0]
    for line in lines:
        starts.append(starts[-1] + len(line.encode("utf-8")))
    data = module.source.encode("utf-8")
    spans = {(starts[n.lineno - 1] + n.col_offset, starts[n.end_lineno - 1] + n.end_col_offset): t
             for n, t in edits}
    if any(isinstance(n, ast.Name) for n, _t in edits):
        for n in ast.walk(module.tree):
            if isinstance(n, ast.ImportFrom) and any(a.name in family for a in n.names):
                end = starts[n.end_lineno - 1] + n.end_col_offset
                spans[(end, end)] = (f"\n{' ' * n.col_offset}from {'.' * n.level}"
                                     f"{n.module or ''} import {row}")
    if added:
        end = starts[added[0].end_lineno - 1] + added[0].end_col_offset
        spans[(end, end)] = added[1].rstrip("\n")
    for (a, b), text in sorted(spans.items(), reverse=True):
        data = data[:a] + text.encode("utf-8") + data[b:]
    return data.decode("utf-8")


def _plan(project: _Project, stem: str) -> tuple[dict, str]:
    """({path: new source}, table class) for one missing table."""
    homes = {project.classes[c][0].path: project.classes[c][0]
             for _m, _n, c in project.uses if _stem(c) == stem}
    if len(homes) != 1:
        raise _Unclear("the classes live in several files")
    home, row = next(iter(homes.values())), f"{stem}Row"
    family = {n for n in project.pydantic if _stem(n) == stem}
    after = max((project.classes[n][1] for n in family if project.classes[n][0] is home),
                key=lambda c: c.end_lineno)
    source, columns = _table_source(project, home, stem, row, after.end_lineno)
    texts = {}
    for m in project.modules:
        edits = _edits(project, m, stem, row, columns)
        if edits:
            edits += _loosen(m, {id(n) for n, _t in edits})
        if edits or m is home:
            texts[m.path] = _apply(m, edits, row, family, (after, source) if m is home else None)
    for text in texts.values():
        ast.parse(text)
    return texts, row


def add_missing_tables(root: str) -> list[str]:
    """Define the tables that are queried but missing. Returns the changed files."""
    changed: list[str] = []
    try:
        base = Path(config.OUTPUT_DIR)
        for stem in sorted({_stem(c) for _m, _n, c in _read(root).uses}):
            try:
                texts, row = _plan(_read(root), stem)
            except _Unclear as e:
                logger.info(f"  🗄️  [{root}] `{stem}` is queried but is not a table; "
                            f"left for the repair: {e}")
                continue
            for path, text in texts.items():
                rel = path.relative_to(base).as_posix()
                create_file(rel, text)
                changed.append(rel)
            logger.info(f"  🗄️  [{root}] Added the missing table class {row}")
    except Exception as e:
        logger.info(f"  🗄️  Missing-table check skipped: {type(e).__name__}: {e}")
    return list(dict.fromkeys(changed))


def table_note(root: str, rel: str) -> str:
    """What a repair of `rel` must know, when it queries a class that is no table."""
    try:
        names = sorted({c for m, _n, c in _read(root).uses
                        if m.path == Path(config.OUTPUT_DIR) / rel})
        if not names:
            return ""
        listed = ", ".join(f"`{n}`" for n in names)
        return (f" {listed}: a pydantic class, which the database cannot query. No table "
                f"class exists for it. Define a SQLAlchemy class with the same fields in "
                f"this file, on the project's declarative Base and before create_all runs, "
                f"and use it in every query and db.add.")
    except Exception as e:
        logger.info(f"  🗄️  Missing-table note skipped: {type(e).__name__}: {e}")
        return ""
