"""
One file opens the database, and every other file asks it.

Build `a0215a7e` (2026-12-29) planned three route modules and no `database.py`.
Nobody was told to provide a connection, so `books.py` invented a sqlite3 one,
`members.py` and `loans.py` borrowed it and used it as a SQLAlchemy session,
and 7 of 18 routes answered 500.

When `models.py` holds SQLAlchemy tables, everything `database.py` has to say
follows from it, so it is written here rather than asked for. Read-only, never
raises, no LLM.
"""

from __future__ import annotations

import ast

OWNER_NAMES = ("database.py", "db.py")


def _calls(node) -> str:
    """`f` for a call to `f(...)` or `x.f(...)`."""
    if not isinstance(node, ast.Call):
        return ""
    return getattr(node.func, "id", None) or getattr(node.func, "attr", "") or ""


def sqlalchemy_tables(source: str) -> dict | None:
    """
    {"base": name, "engine": bool} when `source` declares SQLAlchemy tables on
    one Base of its own, or None. An async engine is another shape: None.
    """
    try:
        tree = ast.parse(source or "")
    except (SyntaxError, ValueError):
        return None
    bases, engine, tables = [], False, []
    for node in tree.body:
        if isinstance(node, (ast.Assign, ast.AnnAssign)) and node.value is not None:
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            names = [t.id for t in targets if isinstance(t, ast.Name)]
            made_by = _calls(node.value)
            if made_by == "declarative_base":
                bases += names
            elif made_by == "create_async_engine":
                return None
            elif made_by == "create_engine" and "engine" in names:
                engine = True
        elif isinstance(node, ast.ClassDef):
            parents = [getattr(b, "id", getattr(b, "attr", "")) for b in node.bases]
            if "DeclarativeBase" in parents:
                bases.append(node.name)
            elif any(isinstance(i, ast.Assign) and any(
                    getattr(t, "id", "") == "__tablename__" for t in i.targets)
                    for i in node.body):
                tables.append(parents)
    if len(bases) != 1 or not any(bases[0] in p for p in tables):
        return None
    return {"base": bases[0], "engine": engine}


_ENGINE = '''
# DATABASE_URL overrides this; the default is a file beside this one, so it is
# the same database whatever folder the app is started from.
DATABASE_URL = os.getenv("DATABASE_URL") or (
    "sqlite:///" + (Path(__file__).resolve().parent / "app.db").as_posix())

engine = create_engine(
    DATABASE_URL,
    connect_args={"check_same_thread": False} if DATABASE_URL.startswith("sqlite") else {},
)
'''


def database_module(models_source: str) -> str | None:
    """The whole `database.py` for these models, or None if they are not ours."""
    found = sqlalchemy_tables(models_source)
    if not found:
        return None
    base, own = found["base"], found["engine"]
    head = ('"""The one place that opens the database. Every other file uses '
            'get_db()."""\n')
    if own:
        head += ("from sqlalchemy.orm import sessionmaker\n\n"
                 f"from models import {base}, engine\n")
    else:
        head += ("import os\nfrom pathlib import Path\n\n"
                 "from sqlalchemy import create_engine\n"
                 "from sqlalchemy.orm import sessionmaker\n\n"
                 f"from models import {base}\n" + _ENGINE)
    return head + f'''
SessionLocal = sessionmaker(bind=engine, autoflush=False)


def init_db() -> None:
    """Create every table models.py declares. Safe to call more than once."""
    {base}.metadata.create_all(bind=engine)


def get_db():
    """A session for one request: `db: Session = Depends(get_db)`."""
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


init_db()
'''


def connection_contract(owner: str, file_path: str, route_modules: list,
                        sqlalchemy: bool) -> str:
    """The prompt line that says where a connection comes from, for one file."""
    module = owner.rsplit("/", 1)[-1][:-3]
    here = file_path.replace("\\", "/")
    name = here.rsplit("/", 1)[-1].lower()
    if here == owner:
        return ("- DATABASE CONNECTION: this file is the ONLY one that connects. "
                "It also defines `get_db()`, a plain generator with no decorator: "
                "open `sqlite3.connect(DB_PATH, check_same_thread=False)`, set "
                "`row_factory = sqlite3.Row`, `yield` it, close it in `finally`. "
                "DB_PATH is a file beside this one. Call `init_db()` once on the "
                "last line. Import no route module.\n")
    if here in route_modules:
        kind = ("a SQLAlchemy Session" if sqlalchemy else
                "an sqlite3 connection whose rows are read as `row[\"name\"]`; "
                "commit after a write")
        return (f"- DATABASE CONNECTION: `from {module} import get_db`, then "
                f"`db = Depends(get_db)` in each handler. It yields {kind}. Pass "
                f"`db` on to services. Never connect, create an engine or define "
                f"another get_db here.\n")
    if name in ("models.py", "schemas.py", "services.py", "crud.py"):
        return (f"- DATABASE CONNECTION: only {owner} connects. Do not connect or "
                f"create an engine here"
                + ("" if name in ("models.py", "schemas.py") else
                   "; take the open connection as the first parameter, `db`")
                + ".\n")
    return ""
