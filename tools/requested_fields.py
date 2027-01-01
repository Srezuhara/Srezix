"""
Fields the prompt names, against the fields the API delivers. Deterministic
(regex + AST via `tools.api_contract`), no LLM, never raises.

Row 1 (`c9a8e33f` 2026-09-27, `f9c3acf2` 2026-12-12): the prompt asked for a
Task with `id, title, done, created_at`. Both builds stored `completed` and
`created_at`, returned neither `done` nor `created_at`, and accepted
`completed` in no request, so a task could never be marked done. Every check
passed and the handoff was silent. This module gives the handoff the sentence.

Deliberately narrow, because a checker that fires on a correct build is worse
than none:

  * It reads only EXPLICIT field lists: `Task entity: id, title, done` or
    `bookmarks (id, url, title, tags, created_at)`: three or more lowercase
    identifiers. In the corpus of 27 distinct prompts, 2 carry such a list
    (rows 1 and 2).
  * A sentence ("add an expense with a description, an amount and a category")
    is read by `prose_fields`, and only one thing is ever said of those: the
    word appears nowhere in the app. `expense_tracker_6c4eeb20` (2026-12-29)
    and live build `4c844317` were asked for a category and had none.
  * It judges only a FastAPI app whose routes `extract_contract` can read.
  * `extract_contract` resolves models only partly (a plain class, a model
    from an unreadable import). Silence from it is never read as absence:
    - "declared but no route returns it" needs EVERY route's response model
      resolved (and at least one);
    - "can never be set" needs every POST/PUT/PATCH body resolved, and is
      said only of a field the API returns that is not server-made (`id`,
      `*_at`, `created*`/`updated*`);
    - "not in the build at all" needs the word, and its usual renames, to
      appear NOWHERE in the app's Python.
  Measured 2026-12-12 on every saved build whose prompt carries a list (24):
  see `test_phase27.py` [RF] for the corpus anchors.
"""
from __future__ import annotations

import ast
import re
from pathlib import Path

from tools.api_contract import extract_contract, _py_sources

_IDENT = r"[a-z_][a-z0-9_]*"
_LIST = rf"{_IDENT}(?:\s*(?:,\s*(?:and\s+)?|\s+and\s+){_IDENT}){{2,}}"
_ENTITY_COLON = re.compile(
    rf"\b([A-Z][A-Za-z0-9]*)\s+(?:entity|model|table|record|resource)\s*"
    rf"(?::|with fields|with the fields|with)\s*({_LIST})")
_PARENS = re.compile(rf"\b([A-Za-z][A-Za-z0-9_]*)\s*\(\s*({_LIST})\s*\)")

#: What a renamed field is usually called instead. Only used to say "the API
#: calls it X"; a synonym is never taken as proof the field is right.
_SYNONYMS = {
    "done": ("completed", "is_done", "is_completed", "complete", "finished", "is_complete"),
    "completed": ("done", "is_done", "is_completed", "complete"),
    "created_at": ("created", "created_on", "date_created", "timestamp", "createdat"),
    "updated_at": ("updated", "updated_on", "modified_at", "date_updated"),
    "url": ("link", "href", "uri"),
    "tags": ("tag", "labels", "tag_list"),
    "title": ("name",),
    "name": ("title",),
}
_CREATE_TABLE = re.compile(r"CREATE\s+TABLE[^(]*\(([^;]*?)\)\s*(?:;|$|\"|')", re.I | re.S)


def requested_fields(prompt: str) -> list[tuple[str, list[str]]]:
    """[(entity, [field, ...])] for every explicit field list in the prompt."""
    out = []
    for pat in (_ENTITY_COLON, _PARENS):
        for m in pat.finditer(prompt or ""):
            fields = [f for f in re.split(r"\s*,\s*(?:and\s+)?|\s+and\s+", m.group(2).strip()) if f]
            if len(fields) >= 3 and all(re.fullmatch(_IDENT, f) for f in fields):
                if not any(fields == seen for _, seen in out):
                    out.append((m.group(1), fields))
    return out


_ART = r"(?:an?|the|its|their)\s+"
_NOUN = r"[A-Za-z][A-Za-z_-]*(?:\s[A-Za-z][A-Za-z_-]*)?"
#: "add an expense with a description, an amount and a category". The verb is
#: what tells a record's fields from "an app with a FastAPI backend, a SQLite
#: database and a React frontend"; the article is what tells them from "with
#: drag-and-drop boards, due dates and local storage".
_PROSE = re.compile(
    r"\b(?:add|create|record|save|enter|log|store|update)s?\b[^.:;()]{0,60}?\bwith\s+"
    rf"({_ART}{_NOUN}(?:\s*,\s*(?:and\s+)?(?:{_ART})?{_NOUN})*\s*,?\s+and\s+"
    rf"(?:{_ART})?{_NOUN})(?=\s*(?:[.,;]|$))", re.I)
_APP_PARTS = re.compile(
    r"\b(?:backend|frontend|database|api|server|ui|interface|app|page|dashboard|"
    r"storage|support|form|button|tests?|endpoints?|react|fastapi|sqlite)\b", re.I)
_PROSE_RENAMES = {
    "description": ("note", "title", "name", "detail"),
    "amount": ("price", "cost", "sum"),
    "title": ("name",), "name": ("title",),
    "url": ("link", "href", "uri"),
    "tag": ("label",), "category": ("categories",),
}
_WORD = re.compile(r"[A-Za-z][A-Za-z0-9_]*")
_PART = re.compile(r"[A-Z]?[a-z0-9]+|[A-Z]+")


def prose_fields(prompt: str) -> list[str]:
    """Fields named in a sentence: `add X with a A, a B and a C`."""
    out: list[str] = []
    for m in _PROSE.finditer(prompt or ""):
        names = [re.sub(rf"^{_ART}", "", part.strip(), flags=re.I).lower()
                 for part in re.split(r"\s*,\s*(?:and\s+)?|\s+and\s+", m.group(1))
                 if part.strip()]
        if any(_APP_PARTS.search(n) for n in names):
            continue
        out.extend(n for n in names if n not in out)
    return out


def _app_text(project_dir: Path) -> str:
    """The app's own Python, script and page text, tests left out."""
    skip = {"node_modules", "__pycache__", "dist", "build", "venv", ".venv", "tests", "test"}
    parts = []
    for p in sorted(project_dir.rglob("*")):
        rel = p.relative_to(project_dir)
        if (p.suffix.lower() not in (".py", ".js", ".jsx", ".ts", ".tsx", ".html")
                or skip & {x.lower() for x in rel.parts[:-1]}
                or p.name.startswith("test_") or p.is_symlink() or not p.is_file()):
            continue
        parts.append(p.read_text(encoding="utf-8", errors="ignore"))
    return "\n".join(parts)


def _prose_gaps(project_dir: Path, names: list[str]) -> list[str]:
    """
    Only what appears NOWHERE, not even as part of a name (`category_id`,
    `newCategory`). Which name a build chose, or how it wired it, is not judged:
    a sentence is a looser request than a field list. A short word has to be a
    whole part of a name, or "tag" would be found in "percentage".
    """
    text = _app_text(project_dir)
    if not text.strip():
        return []
    low = text.lower()
    parts: set[str] = set()
    for ident in set(_WORD.findall(text)):
        if not ident.startswith("__"):
            parts.update(x.lower().rstrip("s") for x in _PART.findall(ident))

    def present(word: str) -> bool:
        joined = re.sub(r"[\s-]+", "", word)
        if len(joined) >= 6 and any(
                f in low for f in (word, joined, re.sub(r"[\s-]+", "_", word))):
            return True
        return all(w.rstrip("s") in parts for w in re.split(r"[\s_-]+", word))

    return [f"{name}: not in the build at all" for name in names
            if not any(present(w) for w in (name, *_PROSE_RENAMES.get(name, ())))]


def _server_made(name: str) -> bool:
    return (name == "id" or name.endswith("_at") or name.startswith("created")
            or name.startswith("updated") or name in ("timestamp", "date_created"))


def _declared_fields(sources: dict) -> set[str]:
    """Every field-like name a class declares (Pydantic, dataclass, ORM), and CREATE TABLE columns."""
    names: set[str] = set()
    for src in sources.values():
        try:
            tree = ast.parse(src)
        except Exception:
            tree = None
        if tree is not None:
            for cls in (n for n in ast.walk(tree) if isinstance(n, ast.ClassDef)):
                for st in cls.body:
                    if isinstance(st, ast.AnnAssign) and isinstance(st.target, ast.Name):
                        names.add(st.target.id)
                    elif isinstance(st, ast.Assign) and isinstance(st.value, ast.Call):
                        names.update(t.id for t in st.targets if isinstance(t, ast.Name)
                                     and not t.id.startswith("_"))
        for m in _CREATE_TABLE.finditer(src):
            for part in m.group(1).split(","):
                word = part.strip().split()
                if word and re.fullmatch(_IDENT, word[0].lower()) and word[0].upper() not in (
                        "PRIMARY", "FOREIGN", "UNIQUE", "CHECK", "CONSTRAINT"):
                    names.add(word[0].lower())
    return names


def _alias_in(field: str, pool: set[str]) -> str | None:
    if field in pool:
        return field
    return next((s for s in _SYNONYMS.get(field, ()) if s in pool), None)


def _mentioned(word: str, sources: dict) -> bool:
    pat = re.compile(rf"\b{re.escape(word)}\b")
    return any(pat.search(src) for src in sources.values())


def find_field_gaps(project_dir, prompt: str) -> dict:
    """
    {"judged": bool, "findings": [str, ...]}. `judged` is False when the prompt
    has no explicit field list or the project has no readable FastAPI routes:
    silence then means "not asked", never "fine".
    """
    try:
        wanted = requested_fields(prompt)
        listed = {f for _, fields in wanted for f in fields}
        spoken = [f for f in prose_fields(prompt) if f not in listed]
        if not wanted and not spoken:
            return {"judged": False, "findings": []}
        routes = extract_contract(project_dir)
        if not routes:
            return {"judged": False, "findings": []}
        sources = _py_sources(Path(project_dir))
        returned = {f[0] for r in routes for f in r["response_fields"]}
        accepted = {f[0] for r in routes for f in r["body_fields"]}
        declared = _declared_fields(sources)
        with_response = [r for r in routes if r["response"]]
        out_known = bool(with_response) and all(r["response_fields"] for r in with_response)
        writers = [r for r in routes if r["method"] in ("POST", "PUT", "PATCH")]
        in_known = bool(writers) and all(r["body_fields"] for r in writers)

        findings = []
        for entity, fields in wanted:
            for f in fields:
                got = _alias_in(f, returned | accepted)
                if got is None:
                    kept = _alias_in(f, declared)
                    if kept is not None and out_known:
                        findings.append(
                            f"{entity}.{f}: declared (as `{kept}`) but no route returns or accepts it"
                            if kept != f else
                            f"{entity}.{f}: declared but no route returns or accepts it")
                    elif not any(_mentioned(w, sources) for w in (f, *_SYNONYMS.get(f, ()))):
                        findings.append(f"{entity}.{f}: not in the build at all")
                    continue
                notes = []
                if got != f:
                    notes.append(f"the API calls it `{got}`")
                if (in_known and got in returned and got not in accepted
                        and not _server_made(f) and not _server_made(got)):
                    notes.append("no create or update request accepts it, so it can never be set")
                if notes:
                    findings.append(f"{entity}.{f}: " + "; ".join(notes))
        if spoken:
            findings.extend(_prose_gaps(Path(project_dir), spoken))
        return {"judged": True, "findings": findings}
    except Exception:
        return {"judged": False, "findings": []}
