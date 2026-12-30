"""
A page told to refresh, through a component that never passes the word on.

    <BookForm onSuccess={refresh} />     export default function BookForm() {
    <BookList />                           await api.post('/books', …)

`BookForm` takes no props, so `refresh` is never called; and where the refresh
only raises a counter, nothing reads the counter. The book is saved and does
not appear until the page is reloaded (build `5f761b6d`, 2026-12-29); in
`6c4eeb20` a total kept its old value after a delete.

Both halves are joined here, only where the parent's own code says that is what
it meant: the handler takes no arguments, sends nothing itself, and refreshes.
Every write the child makes must have a place where it has clearly succeeded,
or the child is left alone. No LLM.
"""

from __future__ import annotations

import re
from pathlib import Path

from tools.api_contract import _skipped
from tools.double_save import _EXTS, _ID, _balanced, _resolve
from tools.js_text import CLIENT, args_at, close_of, mask

_WRITE = re.compile(CLIENT + r"\s*\.\s*(?:post|put|patch|del|delete)\s*(?=\()")
_READ = re.compile(CLIENT + r"\s*\.\s*get\s*(?=\()")
_DEFAULT = re.compile(rf"\bexport\s+default\s+function\s+{_ID}\s*(?=\()")
#: A prop named for leaving a form is not the word that something was saved.
_LEAVES = re.compile(r"cancel|close|back|dismiss|toggle|error|fail|logout", re.I)


def _word(name: str) -> str:
    return rf"(?<![\w$.]){re.escape(name)}(?![\w$])"


def _handler_text(masked: str, name: str) -> str | None:
    """The body of a parameterless `name`, defined once; None otherwise."""
    hits = list(re.finditer(
        rf"\bconst\s+{re.escape(name)}\s*=\s*(?:(?:React\s*\.\s*)?useCallback\s*\(\s*)?"
        rf"(?:async\s*)?\(\s*\)\s*=>\s*"
        rf"|\bfunction\s+{re.escape(name)}\s*\(\s*\)\s*(?=\{{)", masked))
    if len(hits) != 1:
        return None
    start = hits[0].end()
    if masked[start: start + 1] == "{":
        end = close_of(masked, start)
        return None if end is None else masked[start: end + 1]
    m = re.compile(rf"{_ID}\s*(?=\()").match(masked, start)     # one call
    end = close_of(masked, m.end()) if m else None
    return None if end is None else masked[start: end + 1]


def _counters(masked: str) -> dict[str, str]:
    """{setter: state} for `const [k, setK] = useState(<number>)`."""
    return {m.group(2): m.group(1) for m in re.finditer(
        rf"\[\s*({_ID})\s*,\s*({_ID})\s*\]\s*=\s*(?:React\s*\.\s*)?useState\s*\(\s*\d+\s*\)",
        masked)}


def _raises(body: str, setter: str, state: str) -> bool:
    return bool(re.search(
        _word(setter) + rf"\s*\(\s*(?:\(?\s*({_ID})\s*\)?\s*=>\s*\1|{re.escape(state)})"
                        r"\s*\+\s*1\s*\)", body))


def _readers(masked: str, setter: str, state: str, tag: dict) -> tuple[int, int]:
    """
    How often the page reads a counter, and how often apart from `tag`'s own
    key. Its declaration, and the read inside `setK(k + 1)`, are not reads.
    """
    spans = [m.span() for m in re.finditer(
        _word(setter) + rf"\s*\(\s*{re.escape(state)}\s*\+\s*1\s*\)", masked)]
    spans += [m.span() for m in re.finditer(
        rf"\[\s*{re.escape(state)}\s*,\s*{re.escape(setter)}\s*\]", masked)]
    at = [m.start() for m in re.finditer(_word(state), masked)
          if not any(a <= m.start() < b for a, b in spans)]
    own = [i for i in at if tag["at"] <= i < tag["end"]
           and re.search(r"(?<![\w$-])key\s*=\s*\{\s*$", masked[tag["at"]: i])]
    return len(at), len(at) - len(own)


def _tags(text: str, masked: str, path: Path):
    """Every `<Child …>` of an imported component: file, name, span, props."""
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
            inside = masked[tag.end(): i]
            yield {"file": child, "name": m.group(1), "at": tag.end(), "end": i,
                   "key": bool(re.search(r"(?<![\w$-])key\s*=", inside)),
                   "props": re.findall(rf"({_ID})\s*=\s*\{{\s*({_ID})\s*\}}", inside)}


def _no_props(text: str) -> tuple[str, re.Match] | None:
    """(masked, signature) when the default component declares no parameters."""
    masked = mask(text)
    hits = list(_DEFAULT.finditer(masked))
    if len(hits) != 1 or not re.match(r"\(\s*\)", masked[hits[0].end():]):
        return None
    return masked, hits[0]


def _tell(text: str, prop: str) -> str | None:
    """The child, taking `prop` and calling it after each write succeeds."""
    found = _no_props(text)
    if found is None or re.search(_word(prop), found[0]):
        return None
    masked, sig = found
    writes = list(_WRITE.finditer(masked))
    if not writes:
        return None
    effects = []
    for m in re.finditer(r"\buseEffect\s*(?=\()", masked):
        end = close_of(masked, m.end())
        if end is None:
            return None
        effects.append((m.end(), end))
    edits = []
    for w in writes:
        if w.start() < sig.end() or any(a < w.start() < b for a, b in effects):
            return None                # telling the parent on load would loop
        got = args_at(text, masked, w.end())
        if got is None:
            return None
        end, before = got[1], masked[: w.start()]
        if re.search(r"\bawait\s*$", before):
            # `await …;` or `const x = await …;` as a statement of its own.
            line = re.search(r"[^\n;{}]*$", before).group(0)
            if not re.fullmatch(
                    rf"\s*(?:(?:const|let|var)\s+(?:{_ID}|\{{?[\w\s,$]*)\s*=\s*|{_ID}\s*=\s*)?"
                    r"await\s*", line):
                return None
            stop = re.match(r"[ \t]*(?:;|(?=\r?\n))", masked[end:])
            if not stop:
                return None
            at = end + stop.end()
            nxt = re.match(r"\s*(.?)", masked[at:]).group(1)
            if nxt in ("", ".", "?", ")", ",", "+", "&", "|"):
                return None            # the statement goes on
            if re.search(r"\b(?:if|else|for|while)\b[^{};]*$", before):
                return None            # an unbraced branch takes ONE statement
            indent = re.search(r"[ \t]*$", re.split(r"\S", masked[
                masked.rfind("\n", 0, w.start()) + 1: w.start()], maxsplit=1)[0]).group(0)
            edits.append((at, f"\n{indent}{prop}?.();"))
            continue
        # A chain: say it after the last `.then(…)`, before `.catch(…)`.
        while True:
            then = re.match(r"\s*\.\s*then\s*(?=\()", masked[end:])
            if not then:
                break
            step = args_at(text, masked, end + then.end())
            if step is None or len(step[0]) != 1:
                return None            # `.then(ok, failed)`
            end = step[1]
        if not re.match(r"\s*(?:\.\s*(?:catch|finally)\b|[;\n}])", masked[end:]):
            return None
        edits.append((end, f".then((done) => {{ {prop}?.(); return done; }})"))
    for at, piece in sorted(edits, reverse=True):
        text = text[:at] + piece + text[at:]
    text = text[: sig.end()] + re.sub(r"^\(\s*\)", f"({{ {prop} }})", text[sig.end():], count=1)
    return text if _balanced(text) else None


def _plan(path: Path, text: str) -> dict | None:
    """{"write": {file: text}, "what": […]} for one parent, or None."""
    masked = mask(text)
    tags = list(_tags(text, masked, path))
    counters = _counters(masked)
    write: dict[Path, str] = {}
    what: list[str] = []
    rekey: dict[int, str] = {}
    source = {t["file"]: t["file"].read_text(encoding="utf-8") for t in tags}

    def loads_itself(tag) -> bool:
        found = _no_props(source[tag["file"]])
        return bool(found) and bool(_READ.search(found[0]))

    for tag in tags:
        for prop, name in tag["props"]:
            if _LEAVES.search(prop) or tag["file"] in write:
                continue
            if sum(t["file"] == tag["file"] for t in tags) != 1:
                continue
            body = _handler_text(masked, name)
            if body is None or _WRITE.search(body):
                continue
            raised = [s for s, k in counters.items() if _raises(body, s, k)]
            reads = bool(_READ.search(body)) or any(
                _READ.search(_handler_text(masked, f) or "")
                for f in re.findall(rf"(?<![\w$.])({_ID})\s*\(\s*\)", body))
            # Counters nothing reads: the lists that load themselves are what
            # they were for.
            seen = {counters[s]: _readers(masked, s, counters[s], tag) for s in raised}
            idle = {k for k, (reads_, _) in seen.items() if reads_ == 0}
            targets = [t for t in tags if idle and not t["key"] and loads_itself(t)]
            if not reads and not any(other for _, other in seen.values()) \
                    and all(t is tag for t in targets):
                continue               # it would only restart the child itself
            told = _tell(source[tag["file"]], prop)
            if told is None:
                continue
            write[tag["file"]] = told
            what.append(f"{tag['name']} now calls `{prop}` after it saves")
            for t in targets:
                rekey[t["at"]] = sorted(idle)[0]
                note = f"{t['name']} reloads when `{sorted(idle)[0]}` changes"
                if note not in what:
                    what.append(note)
    if not write:
        return None
    if rekey:
        for at in sorted(rekey, reverse=True):
            text = text[:at] + f" key={{{rekey[at]}}}" + text[at:]
        if not _balanced(text):
            return None
        write[path] = text
    return {"write": write, "what": what}


def find_lost_refreshes(project_dir) -> list[dict]:
    """[{"file", "what", "write": {relative path: new text}}]. Never raises."""
    root = Path(project_dir)
    found: list[dict] = []
    for path in sorted(root.rglob("*")):
        try:
            if (path.suffix not in _EXTS or _skipped(path.relative_to(root))
                    or not path.is_file() or ".test." in path.name):
                continue
            plan = _plan(path, path.read_text(encoding="utf-8"))
            if plan:
                found.append({
                    "file": path.relative_to(root).as_posix(), "what": plan["what"],
                    "write": {p.resolve().relative_to(root.resolve()).as_posix(): t
                              for p, t in plan["write"].items()}})
        except Exception:
            continue
    return found


def repair_lost_refreshes(project_dir, write) -> list[str]:
    """Join each one up. `write(rel, text)` stores a file. Returns what changed."""
    done: list[str] = []
    for _ in range(4):                 # one repair can be another's parent
        found = find_lost_refreshes(project_dir)
        if not found:
            break
        for rel, text in found[0]["write"].items():
            write(rel, text)
        done += [f"{found[0]['file']}: {w}" for w in found[0]["what"]]
    return done
