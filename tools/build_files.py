"""
tools/build_files.py — walking a build directory without being led out of it.

Generated code runs with its build folder mounted read-write, so it can create
symlinks there. On a POSIX host the container's paths ARE the host's paths
(`tools/sandbox.py`), so a link like `x -> /srv/.../platform.db` or
`-> /proc/self/environ` written by a generated app points at the real host file,
and every host-side reader that follows it (the ZIP download, the report
routes, the public gallery report, refine and remix copies) would hand that
file to whoever asked for the build.

Two layers, both here:

  * `purge_escaping_links(root)` runs after every sandboxed program exits and
    deletes any link whose target leaves the build. Links INSIDE the build are
    kept: `npm install` makes `node_modules/.bin/*` relative links that the
    React builds need.
  * `iter_files` / `read_confined` are for the readers that serve a build to a
    person. They never follow a link at all, so a link created after the purge
    (or by an old build) still cannot leak.

A third layer is for the WRITERS (security review 2026-12-15, F1-F3):

  * `clean_rel` / `confined` turn a path a model planned (`src/app.py`) into a
    path inside the build, refusing `..`, drive names and any link on the way.
    `src/../../platform.db` used to pass the change planner untouched.
  * `write_text_nofollow` / `write_bytes_nofollow` / `copy_nofollow` are the
    pipeline's writes into a build after generated code has run. They never
    write THROUGH a link (or into a FIFO): whatever sits at the destination is
    replaced by a regular file, and a parent folder that leads out of the
    build is refused.
"""
from __future__ import annotations

import logging
import os
import shutil
import stat
from pathlib import Path, PurePosixPath
from typing import Iterator

logger = logging.getLogger(__name__)


class PathEscape(PermissionError):
    """A path that would leave its build, or reach a file through a link.

    A PermissionError (so an OSError) on purpose: every pipeline write is
    already wrapped in `except OSError` or `except Exception`, so a refused
    write is reported where a failed one was, never escaping as a crash.
    """


def _inside(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
        return True
    except ValueError:
        return False


def _target_escapes(link: Path, root: Path) -> bool:
    """True when the link's target is outside `root` (or cannot be resolved)."""
    try:
        target = Path(os.path.realpath(link))
    except (OSError, RuntimeError):
        return True
    return not _inside(target, root)


#: Past either of these a build folder is not something this module can vouch
#: for, and it says so instead of checking part of it.
MAX_DEPTH = 100
MAX_ENTRIES = 500_000


class UncheckableBuild(RuntimeError):
    """A build folder that could not be checked completely after a run."""


def _walk_strict(base: Path) -> Iterator[tuple[str, list[str], list[str]]]:
    """
    `os.walk` that sees EVERY folder or raises (security scan 2026-12-29).

    `os.walk` silently skips a folder it cannot list, and generated code runs
    as the same uid as this process, so a program could `chmod 0311` its own
    build and the purge below found nothing to remove. It is also recursive on
    Python 3.11, so a folder nested 1,000 deep ended the purge with a
    RecursionError. This one gives itself back the owner's permissions first,
    keeps its own stack, never enters a link, and raises on anything it cannot
    read or that is past the caps.
    """
    if not base.is_dir():
        return
    stack = [(str(base), 0)]
    seen = 0
    while stack:
        folder, depth = stack.pop()
        if depth > MAX_DEPTH:
            raise UncheckableBuild(f"{base}: folders nested more than {MAX_DEPTH} deep")
        if os.name != "nt":                  # Windows has no owner bits to lose
            mode = stat.S_IMODE(os.lstat(folder).st_mode)
            if mode & 0o700 != 0o700:
                os.chmod(folder, mode | 0o700)
        dirs, files = [], []
        with os.scandir(folder) as entries:
            for e in entries:
                (dirs if e.is_dir(follow_symlinks=False) else files).append(e.name)
        seen += len(dirs) + len(files)
        if seen > MAX_ENTRIES:
            raise UncheckableBuild(f"{base}: more than {MAX_ENTRIES} entries")
        yield folder, dirs, files
        stack.extend((os.path.join(folder, d), depth + 1) for d in dirs)


def escaping_links(root: str | os.PathLike) -> list[Path]:
    """Every symlink under `root` whose target leaves `root`. Never follows one."""
    base = Path(os.path.realpath(root))
    found: list[Path] = []
    if not base.is_dir():
        return found
    for dirpath, dirnames, filenames in _walk_strict(base):
        for name in dirnames + filenames:
            p = Path(dirpath) / name
            if p.is_symlink() and _target_escapes(p, base):
                found.append(p)
    return found


def purge_escaping_links(root: str | os.PathLike) -> int:
    """Delete every link under `root` that points outside it. Returns the count.

    Raises when one cannot be removed: a link that is still there is still a
    way to the host's files, so the caller must not carry on with the build.
    """
    removed = 0
    for link in escaping_links(root):
        link.unlink()
        removed += 1
    if removed:
        logger.warning(
            f"🔗 Removed {removed} symlink(s) pointing outside the build at {root}")
    return removed


def special_files(root: str | os.PathLike, sizes: dict | None = None) -> list[Path]:
    """FIFOs, sockets and device nodes under `root`. Never follows a link.

    No generated app needs one to be handed over, and each is a trap for a
    host-side reader: opening a FIFO with no writer blocks forever, so the
    remix inventory (which hashes every file) would hang a worker.
    """
    base = Path(os.path.realpath(root))
    found: list[Path] = []
    if not base.is_dir():
        return found
    for dirpath, _dirnames, filenames in _walk_strict(base):
        for name in filenames:
            p = Path(dirpath) / name
            st = os.lstat(p)
            mode = st.st_mode
            if sizes is not None:
                kind = "packages" if "node_modules" in p.parts else "files"
                # The space it takes, so a sparse file is not counted as full.
                used = getattr(st, "st_blocks", None)
                sizes[kind] = sizes.get(kind, 0) + (
                    st.st_size if used is None else used * 512)
            if not (stat.S_ISREG(mode) or stat.S_ISLNK(mode) or stat.S_ISDIR(mode)):
                found.append(p)
    return found


def purge_unsafe(root: str | os.PathLike, sizes: dict | None = None) -> int:
    """
    What runs after every sandboxed program exits: escaping links and special
    files are deleted. Links INSIDE the build stay (`node_modules/.bin`).
    Returns how many entries were removed. RAISES if any part of the folder
    could not be checked or cleaned; the caller must then `quarantine` it.
    """
    removed = purge_escaping_links(root)
    specials = 0
    for p in special_files(root, sizes):
        p.unlink()
        specials += 1
    if specials:
        logger.warning(
            f"🔗 Removed {specials} FIFO/socket/device file(s) from the build at {root}")
    return removed + specials


QUARANTINE = ".quarantine"


def quarantine(root: str | os.PathLike) -> Path | None:
    """
    Take a build folder that could not be checked out of everyone's reach.

    It is MOVED into a dot-folder beside it, which the sandbox never mounts and
    no route reads, so every later reader (the ZIP, the reports, publish,
    refine, the debugger's prompts) finds no such folder. A flag would have to
    be checked in each of those places; a missing folder does not. Returns
    where it went, or None when it could not be moved, in which case the folder
    is made unreadable instead.
    """
    import uuid
    p = Path(os.path.abspath(root))
    try:
        holder = p.parent / QUARANTINE
        holder.mkdir(mode=0o700, exist_ok=True)
        if not os.path.islink(p):
            os.chmod(p, 0o700)
        dest = holder / f"{p.name}-{uuid.uuid4().hex[:8]}"
        os.rename(p, dest)
        logger.error(f"🔒 {p.name} could not be checked after a run and was "
                     f"moved to {dest}")
        return dest
    except OSError as e:
        logger.error(f"🔒 could not quarantine {p}: {e}; making it unreadable")
        try:
            os.chmod(p, 0)
        except OSError as e2:
            logger.error(f"🔒 {p} could not be made unreadable either: {e2}")
        return None


def delete_tree(root: str | os.PathLike) -> None:
    """
    Delete a quarantined folder, however deeply it is nested.

    `shutil.rmtree` is recursive on Python 3.11 and a path has a maximum
    length, and a folder can be in quarantine BECAUSE of its depth. So each
    subfolder is first moved up beside the root, which keeps every path short.
    Never follows a link.
    """
    import uuid
    top = Path(os.path.abspath(root))
    stack = [str(top)]
    while stack:
        folder = stack.pop()
        os.chmod(folder, 0o700)
        with os.scandir(folder) as entries:
            children = [(e.path, e.is_dir(follow_symlinks=False)) for e in entries]
        for path, is_dir in children:
            if is_dir:
                os.chmod(path, 0o700)
                moved = str(top.parent / f"{top.name}.{uuid.uuid4().hex}")
                os.rename(path, moved)
                stack.append(moved)
            else:
                os.unlink(path)
        os.rmdir(folder)


# ── Writers: never through a link ────────────────────────────────────────────

def clean_rel(rel: str) -> str:
    """
    A model-planned relative path, normalised, or PathEscape.

    Leading `./` and `/` are dropped (a model writes `/main.py` meaning the
    project's own `main.py`, and `.lstrip("./")` used to do this), but a
    dot-file keeps its dot. Refused: an empty path, any `..` part, a `:` in a
    part (a Windows drive or NTFS stream) and a NUL byte.
    """
    s = (rel or "").strip().replace("\\", "/")
    while s.startswith("./") or s.startswith("/"):
        s = s[2:] if s.startswith("./") else s[1:]
    if "\x00" in s:
        raise PathEscape(f"{rel!r}: contains a NUL byte")
    parts = [p for p in s.split("/") if p not in ("", ".")]
    if not parts:
        raise PathEscape(f"{rel!r}: an empty path")
    for p in parts:
        if p == "..":
            raise PathEscape(f"{rel!r}: '..' would leave the project")
        if ":" in p:
            raise PathEscape(f"{rel!r}: a drive or stream name is not a project path")
    return "/".join(parts)


def confined(root: str | os.PathLike, rel: str) -> Path:
    """
    `root / rel`, guaranteed inside `root` and reached through no link.

    Every part on the way is checked with `lstat`, so a folder a generated
    program replaced with a link (even one pointing inside the build) is
    refused rather than followed. The file itself may not exist yet.
    """
    clean = clean_rel(rel)
    base = Path(os.path.realpath(root))
    cur = base
    for part in PurePosixPath(clean).parts:
        cur = cur / part
        if os.path.islink(cur):
            raise PathEscape(f"{rel!r}: reaches {part!r}, which is a link")
    if not _inside(Path(os.path.realpath(cur)), base):
        raise PathEscape(f"{rel!r}: resolves outside the project")
    return cur


def _build_root_of(path: Path) -> Path | None:
    """The build folder a path under OUTPUT_DIR belongs to, else None."""
    try:
        import config
        out = Path(os.path.abspath(config.OUTPUT_DIR))
    except Exception:
        return None
    try:
        rel = Path(os.path.abspath(path)).relative_to(out)
    except ValueError:
        return None
    if len(rel.parts) < 2:
        return None
    return out / rel.parts[0]


def _check_parent(path: Path) -> None:
    """A write under OUTPUT_DIR must land inside the build it names."""
    root = _build_root_of(path)
    if root is None:
        return
    if os.path.islink(root):
        raise PathEscape(f"{path}: its build folder is a link")
    parent = Path(os.path.realpath(path.parent))
    if not _inside(parent, Path(os.path.realpath(root))):
        raise PathEscape(f"{path}: its folder leads outside the build")


def _clear_destination(path: Path) -> None:
    """Remove a link, FIFO, socket or device at `path`; refuse a directory."""
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return
    if stat.S_ISREG(st.st_mode):
        return
    if stat.S_ISDIR(st.st_mode):
        raise IsADirectoryError(f"{path} is a directory")
    os.unlink(path)
    logger.warning(f"🔗 Replaced a non-regular file (link/FIFO) at {path} "
                   "instead of writing through it")


def _open_nofollow(path: Path):
    flags = (os.O_WRONLY | os.O_CREAT | os.O_TRUNC
             | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
             | getattr(os, "O_BINARY", 0))
    return os.open(path, flags, 0o666)


def write_bytes_nofollow(path: str | os.PathLike, data: bytes) -> None:
    """`Path.write_bytes`, except it never writes through a link."""
    p = Path(path)
    _check_parent(p)
    _clear_destination(p)
    fd = _open_nofollow(p)
    with os.fdopen(fd, "wb") as fh:
        fh.write(data)


def write_text_nofollow(path: str | os.PathLike, text: str,
                        encoding: str = "utf-8", errors: str | None = None,
                        *, root: str | os.PathLike | None = None) -> None:
    """`Path.write_text` (same newline handling), never through a link.

    `root`: the build this write belongs to. A path that came out of a tool's
    output must pass it: `_check_parent` alone only knows the path lands in
    SOME build, which let one build's error text rewrite another's files.
    """
    p = Path(path)
    if root is not None and not _inside(Path(os.path.realpath(p.parent)),
                                        Path(os.path.realpath(root))):
        raise PathEscape(f"{path}: outside {root}")
    _check_parent(p)
    _clear_destination(p)
    fd = _open_nofollow(p)
    with os.fdopen(fd, "w", encoding=encoding, errors=errors) as fh:
        fh.write(text)


def copy_nofollow(src: str | os.PathLike, dst: str | os.PathLike,
                  *, keep_times: bool = False) -> None:
    """`shutil.copyfile` (or `copy2` with keep_times) that follows no link.

    The source must be a regular file that is not a link; the destination is
    written as a regular file whatever was there before.
    """
    s = Path(src)
    if os.path.islink(s) or not s.is_file():
        raise PathEscape(f"{s}: not a regular file, so it is not copied")
    write_bytes_nofollow(dst, s.read_bytes())
    if keep_times:
        try:
            shutil.copystat(s, dst, follow_symlinks=False)
        except OSError:
            pass


def iter_files(root: str | os.PathLike) -> Iterator[Path]:
    """Regular files under `root`, sorted, never through or at a symlink."""
    base = Path(root)
    real = Path(os.path.realpath(base))
    out: list[Path] = []
    for dirpath, dirnames, filenames in os.walk(base, followlinks=False):
        # Prune linked directories so the walk cannot be led elsewhere.
        dirnames[:] = [d for d in dirnames if not (Path(dirpath) / d).is_symlink()]
        for name in filenames:
            p = Path(dirpath) / name
            if p.is_symlink() or not p.is_file():
                continue
            if not _inside(Path(os.path.realpath(p)), real):
                continue
            out.append(p)
    yield from sorted(out)


def read_confined(root: str | os.PathLike, path: str | os.PathLike) -> bytes | None:
    """The bytes of `path` if it is a regular, non-linked file inside `root`."""
    p = Path(path)
    real_root = Path(os.path.realpath(root))
    # Any link on the way (the file or a parent directory) is refused.
    probe = p
    while True:
        if probe.is_symlink():
            return None
        if Path(os.path.realpath(probe)) == real_root or probe.parent == probe:
            break
        probe = probe.parent
    if not p.is_file() or not _inside(Path(os.path.realpath(p)), real_root):
        return None
    return p.read_bytes()


def read_text_confined(root: str | os.PathLike, path: str | os.PathLike,
                       encoding: str = "utf-8", errors: str = "replace") -> str | None:
    """`read_confined` as text, with `Path.read_text`'s newline handling."""
    raw = read_confined(root, path)
    if raw is None:
        return None
    return raw.decode(encoding, errors).replace("\r\n", "\n").replace("\r", "\n")


def ignore_links(src_dir: str, names: list[str]) -> set[str]:
    """A `shutil.copytree` ignore that drops every symlink.

    Used with `symlinks=True` as well, so a link is never followed while
    copying and never recreated in the copy.
    """
    return {n for n in names if os.path.islink(os.path.join(src_dir, n))}
