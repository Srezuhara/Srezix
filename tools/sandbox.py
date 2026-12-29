"""
tools/sandbox.py — the one door through which generated code is executed
========================================================================

Phase 25 (ROADMAP_TO_LAUNCH.md). Every place the platform runs something the
LLM wrote — the runtime/CLI/package probes, the generated test suite, the
Debugger's import check, the Tester's pytest and vitest runs, the frontend
debugger's `npm install` (lifecycle scripts are code too) — goes through
`run()` here, and nowhere else calls `subprocess` on a generated project.

Why a seam at all
-----------------
Before this module, nine call sites in six files each built the child's
environment their own way, and every one of them handed generated code the
platform's ENTIRE environment: `.env` is loaded into `os.environ` at import
time, so each probe of a generated app could read all eight operator Groq keys
with `os.environ`. `runtime_smoke` did not even pass `env=` — the child simply
inherited everything. And `generated_tests` used `env.setdefault(
"DATABASE_URL", ":memory:")`, which means a platform pointed at Postgres would
have handed a generated test suite the production database URL.

Two backends, one interface — `SANDBOX_BACKEND=local|docker`
------------------------------------------------------------
Both apply the environment rules:

  * The child gets an ALLOWLISTED environment: what an interpreter, npm and
    pip need to find programs, temp space, caches and the network — and
    nothing else. Anything the platform itself added (keys, URLs, config) is
    absent unless a caller passes it in `env_extra` deliberately.
  * A secret already present in the platform's environment can never be
    forwarded, even deliberately: `env_extra` values are checked against every
    secret-shaped variable the platform holds, and `run()` refuses.
  * Callers cannot pass `env=` at all, so a later edit cannot quietly go back
    to `dict(os.environ)`.

`local` (an explicit opt-out, `SANDBOX_BACKEND=local`) stops there. It does
NOT isolate the filesystem, network or resources: generated code still runs
as the platform's user, can read any file the platform can (`.env`
included), and can open sockets. A public deployment must refuse to start on
it (Phase 34).

`docker` — THE DEFAULT since 2026-09-12 — runs every call in a throwaway
container of `aiautonomous-sandbox`
(docker/sandbox/Dockerfile):

  * no network, ever: packages are fetched by `install_packages` and
    `npm_install`, in containers that hold nothing from any build and run
    nothing a build wrote; no capabilities; no privilege escalation; a
    read-only root filesystem with a small /tmp; memory, CPU and process
    limits; killed, not just abandoned, when the timeout expires;
  * only what the CALLER names is mounted (`project`, `cwd`, `scratch`) — that
    build's own folder, and the specific temp directory or file the harness
    made for it. A path merely mentioned in the arguments earns nothing: they
    can carry text a generated program printed. Never the
    repository, never `.env`, never another build, never a whole temp root;
  * each build gets its OWN Python environment (a Docker volume), installed
    from its own requirements.txt, and a package the Debugger installs
    mid-build lands there — not in the platform's venv, where one build's
    installs used to decide whether the next build's imports passed. Generated
    code gets it READ-ONLY, so it cannot plant something a later call runs.

Host paths are rewritten on the way in. On Windows the container cannot use
`C:\\...`, so each mount gets a container path under /work and every
occurrence in the arguments, the working directory and PYTHONPATH is
translated — including inside `python -c` source, which is where the Debugger's
import check carries its paths. On a POSIX host mounts keep their own path and
nothing needs rewriting.

Deterministic, no LLM, no tokens.
"""

from __future__ import annotations

import os
import re
import subprocess
from collections.abc import Mapping, Sequence

# Inherited from the platform's environment ONLY if named here. Everything
# else — above all anything `.env` put there — is absent in the child.
_INHERITED = frozenset({
    # Finding programs, and the OS itself. Windows needs SYSTEMROOT for the
    # socket and random modules; without it a generated FastAPI app cannot
    # even bind its test client.
    "PATH", "PATHEXT", "SYSTEMROOT", "SYSTEMDRIVE", "WINDIR", "COMSPEC", "OS",
    "NUMBER_OF_PROCESSORS", "PROCESSOR_ARCHITECTURE", "PROCESSOR_IDENTIFIER",
    # Temp space, the home directory, and where pip and npm keep their caches.
    "TEMP", "TMP", "TMPDIR", "HOME", "USERPROFILE", "HOMEDRIVE", "HOMEPATH",
    "APPDATA", "LOCALAPPDATA", "PROGRAMDATA", "PROGRAMFILES",
    "PROGRAMFILES(X86)", "PROGRAMW6432", "COMMONPROGRAMFILES",
    "COMMONPROGRAMFILES(X86)", "COMMONPROGRAMW6432", "ALLUSERSPROFILE", "PUBLIC",
    "PROCESSOR_LEVEL", "PROCESSOR_REVISION",
    # Who is running. `getpass.getuser()` reads these and, on Windows, falls
    # back to `import pwd` — which does not exist there. Without USERNAME,
    # `from transformers import ...` died inside the sandbox, so a build whose
    # real defect was a missing function was reported as a transformers
    # import failure: right verdict, wrong finding, wrong repair target.
    # Found by the corpus diff on 2026-09-12.
    "USERNAME", "USER", "LOGNAME", "USERDOMAIN", "COMPUTERNAME",
    # Locale and time.
    "LANG", "LANGUAGE", "LC_ALL", "LC_CTYPE", "TZ",
    # Egress for package installs, and the CA bundle it trusts.
    "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY",
    "http_proxy", "https_proxy", "no_proxy",
    "SSL_CERT_FILE", "SSL_CERT_DIR", "REQUESTS_CA_BUNDLE",
})

# Variable NAMES whose values are treated as secrets for the leak check.
_SECRET_NAME = re.compile(
    r"KEY|SECRET|TOKEN|PASSW|CREDENTIAL|DSN|DATABASE_URL|COOKIE|SESSION|AUTH",
    re.IGNORECASE,
)

# Shorter values are too likely to occur by accident ("1", "true", "groq").
_MIN_SECRET_LEN = 8


class SandboxLeakError(RuntimeError):
    """A caller tried to hand a platform secret to generated code."""


def _secret_values(source: Mapping[str, str]) -> dict[str, str]:
    return {
        name: value for name, value in source.items()
        if _SECRET_NAME.search(name) and len(value or "") >= _MIN_SECRET_LEN
    }


def child_env(
    env_extra: Mapping[str, str] | None = None,
    *,
    source: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """
    The complete environment a child process receives.

    `source` is the platform's environment (defaults to `os.environ`); only the
    allowlisted names are copied from it. `env_extra` is what the caller adds on
    purpose — PYTHONPATH, PYTHONIOENCODING, a throwaway DATABASE_URL.

    Raises SandboxLeakError if any `env_extra` value contains a secret the
    platform holds, whatever name it is passed under.
    """
    source = os.environ if source is None else source
    env = {k: v for k, v in source.items() if k in _INHERITED}

    secrets = _secret_values(source)
    # Phase 29: the build owner's own Groq key is a secret too, and it is in
    # memory, not in the environment this check reads.
    try:
        import llm_client
        ctx = llm_client.current_key_context()
        if ctx is not None and ctx.key:
            secrets["the build owner's Groq key"] = ctx.key
    except Exception:
        pass
    for name, value in (env_extra or {}).items():
        value = str(value)
        for secret_name, secret in secrets.items():
            if secret in value:
                raise SandboxLeakError(
                    f"refusing to pass {name} to generated code: its value "
                    f"contains the platform's {secret_name}"
                )
        env[name] = value
    return env


class SandboxError(RuntimeError):
    """The sandbox itself could not run the command — not the program failing."""


#: The default since 2026-09-12. `local` is an explicit opt-out for development
#: on a machine without Docker — and it isolates nothing, so it is logged.
DEFAULT_BACKEND = "docker"


# ── Host processes for the operator's hand-checks ────────────────────────────
#
# `tools/handchecks/*` start a generated app ON THE HOST and use it the way a
# person would, which a network-less container cannot offer. They used to call
# `subprocess.Popen` with `dict(os.environ)`, so the generated app ran with the
# operator's Groq keys and passwords in its environment, on fixed ports, with a
# stdout PIPE nobody drained (a chatty app blocks on a full pipe), and with no
# cleanup when the script raised (an orphaned uvicorn holding the port, which
# is how a later check once interviewed the WRONG build).

def free_port() -> int:
    """A port nothing is listening on, from the OS, never a fixed number."""
    import socket
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class HostProcess:
    """A long-running generated app on the host, with a scrubbed environment."""

    def __init__(self, args: Sequence[str], *, cwd: str | os.PathLike,
                 env_extra: Mapping[str, str] | None = None) -> None:
        # The environment is refused BEFORE the log exists: a SandboxLeakError
        # raised after it left an empty handcheck_*.log in the temp dir
        # (leak_census, 2026-09-28).
        env = child_env(env_extra)
        self._log = tempfile.NamedTemporaryFile(
            prefix="handcheck_", suffix=".log", delete=False)
        kwargs: dict = {}
        if _IS_WINDOWS:
            kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
        else:
            kwargs["start_new_session"] = True
        try:
            self.proc = subprocess.Popen(
                list(args), cwd=str(cwd), stdout=self._log, stderr=subprocess.STDOUT,
                stdin=subprocess.DEVNULL, env=env, **kwargs)
        except BaseException:
            self._log.close()
            Path(self._log.name).unlink(missing_ok=True)
            raise
        import atexit
        atexit.register(self.stop)

    def poll(self):
        return self.proc.poll()

    def output(self, tail: int = 4000) -> str:
        try:
            self._log.flush()
            return Path(self._log.name).read_text(encoding="utf-8", errors="replace")[-tail:]
        except Exception:
            return ""

    def stop(self) -> None:
        """Kill the process AND its children (uvicorn's reloader, streamlit)."""
        if self.proc.poll() is None:
            try:
                if _IS_WINDOWS:
                    subprocess.run(["taskkill", "/T", "/F", "/PID", str(self.proc.pid)],
                                   capture_output=True, timeout=30)
                else:
                    import signal
                    os.killpg(os.getpgid(self.proc.pid), signal.SIGKILL)
            except Exception:
                pass
            try:
                self.proc.kill()
            except Exception:
                pass
            try:
                self.proc.wait(timeout=10)
            except Exception:
                pass

    def close(self) -> None:
        self.stop()
        try:
            self._log.close()
            os.unlink(self._log.name)
        except Exception:
            pass

    def __enter__(self) -> "HostProcess":
        return self

    def __exit__(self, *exc) -> None:
        self.close()


def host_process(args: Sequence[str], *, cwd: str | os.PathLike,
                 env_extra: Mapping[str, str] | None = None) -> HostProcess:
    """Start a generated app on the host for a hand-check. See `HostProcess`."""
    return HostProcess(args, cwd=cwd, env_extra=env_extra)


def backend() -> str:
    """Which backend runs generated code. Read per call, so tests can switch."""
    name = os.getenv("SANDBOX_BACKEND", DEFAULT_BACKEND).strip().lower() or DEFAULT_BACKEND
    if name not in ("local", "docker"):
        raise SandboxError(f"unknown SANDBOX_BACKEND={name!r} (local | docker)")
    return name


def preflight() -> str:
    """
    Check the sandbox can run BEFORE anything depends on it, and say what it is.

    The server and the CLI call this at startup. On the docker backend an
    unreachable engine or unbuildable image raises SandboxError there — the
    alternative is a server that starts, accepts a build, and fails it at the
    first import check, which reads as the build being broken.
    """
    name = backend()
    if name == "docker":
        ensure_image()
        rt = _runtime_args()                # raises if a configured runtime is missing
        under = f", runtime {rt[1]}" if rt else ", runtime runc (Docker's default)"
        return f"docker ({IMAGE}{under}) — generated code runs isolated in containers"
    return ("local — generated code runs on this machine with NO filesystem, "
            "network or resource isolation (development only; unset "
            "SANDBOX_BACKEND to use docker)")


def run(
    args: str | Sequence[str],
    *,
    timeout: float,
    cwd: str | os.PathLike | None = None,
    env_extra: Mapping[str, str] | None = None,
    shell: bool = False,
    network: bool = False,
    project: str | os.PathLike | None = None,
    image: str | None = None,
    scratch: Sequence[str | os.PathLike] = (),
    **kwargs,
) -> subprocess.CompletedProcess:
    """
    `subprocess.run` for generated code, with the environment decided here.

    Accepts the usual `capture_output`, `text`, `encoding`, `errors` and
    `stdin` keywords and passes them through. `env` is refused: the whole point
    is that no call site builds its own. `timeout` is required, because a
    generated program that never exits must not hold a build forever.
    Raises `subprocess.TimeoutExpired` exactly as `subprocess.run` does, so
    existing handlers keep working.

    `network`, `project`, `image` and `scratch` matter to the docker backend:
      * network — REFUSED there. The build is mounted in these containers, so
        one with a network is generated code online. Use `install_packages`
        or `npm_install`.
      * scratch — temp files or folders the harness made that the call needs
        besides `cwd`. Paths in `args` are translated, never mounted.
      * project — the build this call belongs to, when no path in the call
        says so (a temp copy of the project, a `pip install <name>`). It picks
        which per-build Python environment the call uses.
      * image — a different sandbox image for this call. Phase 27.7: a React
        build is verified in `aiautonomous-sandbox-web:1`, which carries a
        browser and is 1.51 GB, and every other build keeps the 425 MB
        default. The image is built on first use, like the default one.
    """
    if "env" in kwargs:
        raise TypeError(
            "sandbox.run() builds the child environment itself; pass the "
            "variables you mean to add as env_extra"
        )
    env = child_env(env_extra)          # the leak check applies to BOTH backends
    if backend() == "docker":
        return _docker_run(
            args, timeout=timeout, cwd=cwd, env_extra=dict(env_extra or {}),
            shell=shell, network=network, project=project, image=image,
            scratch=scratch,
            **kwargs,
        )
    return subprocess.run(
        args,
        shell=shell,
        cwd=None if cwd is None else str(cwd),
        timeout=timeout,
        env=env,
        **kwargs,
    )


# ══ Docker backend ═══════════════════════════════════════════════════════════

import hashlib    # noqa: E402
import json       # noqa: E402
import logging    # noqa: E402
import sys        # noqa: E402
import tempfile   # noqa: E402
import threading  # noqa: E402
import uuid       # noqa: E402
from pathlib import Path  # noqa: E402

logger = logging.getLogger(__name__)

IMAGE = os.getenv("SANDBOX_IMAGE", "aiautonomous-sandbox:1")
#: Phase 27.7: the image with a browser, for React builds only.
WEB_IMAGE = os.getenv("SANDBOX_WEB_IMAGE", "aiautonomous-sandbox-web:1")
_REPO_ROOT = Path(__file__).resolve().parent.parent
_DOCKERFILE_DIR = _REPO_ROOT / "docker" / "sandbox"
_LABEL = "aiautonomous.sandbox=1"
_IS_WINDOWS = os.name == "nt"
_ENV_PYTHON = "/env/venv/bin/python"
_BASE_PYTHON = "/usr/bin/python3"
_ENV_PATH = "/env/venv/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"

# An absolute Windows path, up to the first character that cannot be in one
# here: whitespace, a quote, or the ; that separates PYTHONPATH entries.
_WIN_PATH = re.compile(r"(?<![A-Za-z0-9])[A-Za-z]:[\\/][^\s\"'<>|*?;,]*")

_image_ready = False
_image_lock = threading.Lock()
_env_ready: dict[str, str] = {}
_env_locks: dict[str, threading.Lock] = {}
_env_locks_guard = threading.Lock()

# ── The OCI runtime (security review 2026-12-15, F5 phase 1) ──────────────────
# Every sandbox container already drops all capabilities, cannot gain
# privileges, has a read-only root and no network unless it installs packages.
# What is left is the kernel itself: generated code talks to the HOST's kernel,
# so one kernel or runc bug is root on the server. `SANDBOX_RUNTIME=runsc`
# (gVisor) puts a user-space kernel between them. Unset, every `docker run` is
# exactly what it was. Set, it is FAIL-CLOSED: if the engine does not have the
# runtime, nothing runs (SandboxError, which every verifier reports as
# not_run), never a silent fall-back to runc.
_RUNTIME_NAME = re.compile(r"[a-z0-9][a-z0-9._-]{0,63}")
_runtime_ready = ""
_runtime_lock = threading.Lock()


def runtime() -> str:
    """The configured runtime name, '' for Docker's default. Read per call."""
    name = os.getenv("SANDBOX_RUNTIME", "").strip()
    if name and not _RUNTIME_NAME.fullmatch(name):
        raise SandboxError(f"SANDBOX_RUNTIME={name!r} is not a runtime name")
    return name


def _runtime_args() -> list[str]:
    """`["--runtime", name]` for EVERY sandbox `docker run`, or `[]` when unset."""
    global _runtime_ready
    name = runtime()
    if not name:
        return []
    with _runtime_lock:
        if _runtime_ready != name:
            try:
                probe = _docker(["info", "--format", "{{json .Runtimes}}"], timeout=30)
                known = json.loads(probe.stdout or "{}") if probe.returncode == 0 else {}
            except (OSError, ValueError, subprocess.SubprocessError):
                known = {}
            if not isinstance(known, dict) or name not in known:
                raise SandboxError(
                    f"SANDBOX_RUNTIME={name}, but the Docker engine has no such "
                    f"runtime (it has: {', '.join(sorted(known)) or 'unknown'}); "
                    "refusing to run generated code without it")
            _runtime_ready = name           # only a SUCCESS is remembered
            logger.info(f"🛡️  Sandbox containers run under the {name!r} runtime")
    return ["--runtime", name]


def _limits() -> list[str]:
    memory = os.getenv("SANDBOX_MEMORY", "2g")
    return [
        "--cap-drop", "ALL",
        "--security-opt", "no-new-privileges",
        "--read-only",
        "--tmpfs", "/tmp:rw,exec,size=512m",
        "--pids-limit", os.getenv("SANDBOX_PIDS", "256"),
        "--memory", memory, "--memory-swap", memory,
        "--cpus", os.getenv("SANDBOX_CPUS", "2"),
    ]


def _docker(args: list[str], timeout: float = 120) -> subprocess.CompletedProcess:
    """The docker CLI itself — platform code, so it keeps the platform's env."""
    return subprocess.run(
        ["docker", *args], capture_output=True, text=True,
        encoding="utf-8", errors="replace", timeout=timeout,
    )


#: Where each image's Dockerfile lives, for the ones this project builds.
_IMAGE_DIRS = {}


def image_dir(image: str) -> Path:
    """The Dockerfile directory for an image this project builds."""
    if image == WEB_IMAGE:
        return Path(__file__).resolve().parent.parent / "docker" / "sandbox-web"
    return _DOCKERFILE_DIR


def ensure_image(image: str | None = None) -> None:
    """The engine is reachable and the sandbox image exists (built if not)."""
    global _image_ready
    image = image or IMAGE
    with _image_lock:
        if _image_ready and image == IMAGE:
            return
        try:
            probe = _docker(["version", "--format", "{{.Server.Version}}"], timeout=30)
        except FileNotFoundError:
            raise SandboxError(
                "SANDBOX_BACKEND=docker, but the docker CLI is not installed") from None
        if probe.returncode != 0:
            # Never fall back to `local` silently: that would run generated code
            # unisolated on a deployment that believes it is isolated.
            raise SandboxError(
                "SANDBOX_BACKEND=docker, but the Docker engine is not reachable: "
                + (probe.stderr or probe.stdout).strip()[:300]
            )
        if _docker(["image", "inspect", IMAGE], timeout=30).returncode != 0:
            logger.info(f"🐳 Building sandbox image {IMAGE} from {_DOCKERFILE_DIR} …")
            built = _docker(["build", "-t", IMAGE, str(_DOCKERFILE_DIR)], timeout=1800)
            if built.returncode != 0:
                raise SandboxError(f"could not build {IMAGE}: {built.stderr[-600:]}")
        _image_ready = True

        # A second image (27.7: the browser one, 1.51 GB). AFTER the default,
        # which it is built FROM, and only when a call asks for it: a build
        # that never verifies React must not pay for a browser.
        if image != IMAGE:
            if _docker(["image", "inspect", image], timeout=30).returncode != 0:
                logger.info(f"🐳 Building sandbox image {image} from "
                            f"{image_dir(image)} … (this one carries a browser)")
                built = _docker(["build", "-t", image, str(image_dir(image))],
                                timeout=3600)
                if built.returncode != 0:
                    raise SandboxError(
                        f"could not build {image}: {built.stderr[-600:]}")


# ── Paths ─────────────────────────────────────────────────────────────────────

def _output_dir() -> Path:
    try:
        import config
        return Path(config.OUTPUT_DIR).resolve()
    except Exception:
        return (_REPO_ROOT / "generated_projects").resolve()


def _key(path: str) -> str:
    """A path as a comparison key: forward slashes, no trailing slash."""
    k = str(path).replace("\\", "/").rstrip("/")
    return k.lower() if _IS_WINDOWS else k


def _inside(child: Path, parent: Path) -> bool:
    c, p = _key(str(child)), _key(str(parent))
    return c == p or c.startswith(p + "/")


class _Plan:
    """What to mount for one call, and how host paths read inside it."""

    def __init__(self) -> None:
        self.mounts: list[tuple[Path, str, bool]] = []   # host, container, readonly
        self.table: list[tuple[str, str]] = []           # host key -> container
        self.projects: list[Path] = []

    def map(self, host: Path, container: str) -> None:
        self.table.append((_key(str(host)), container))
        self.table.sort(key=lambda kv: -len(kv[0]))

    def container_for(self, host: str) -> str | None:
        fwd = str(host).replace("\\", "/").rstrip("/")
        k = _key(host)
        for hk, cont in self.table:
            if k == hk or k.startswith(hk + "/"):
                return cont + fwd[len(hk):]
        return None

    def translate(self, text: str) -> str:
        if not _IS_WINDOWS:
            return text                      # POSIX: mounts keep their own paths
        return _WIN_PATH.sub(lambda m: self.container_for(m.group(0)) or m.group(0), text)


def _container_path(host: Path, windows_target: str) -> str:
    return windows_target if _IS_WINDOWS else str(host)


def _candidates(strings: list[str]) -> list[Path]:
    found: list[Path] = []
    pattern = _WIN_PATH if _IS_WINDOWS else re.compile(r"(?<![\w.:/])/[^\s\"'<>|*?;:,]+")
    for s in strings:
        for token in pattern.findall(s):
            try:
                found.append(Path(token).resolve())
            except Exception:
                pass
    return found


def _plan(strings: list[str], cwd, project, scratch=()) -> _Plan:
    """
    Mount only what the CALLER names — `project`, `cwd` and `scratch` — from
    only two regions:

      * a build's folder under OUTPUT_DIR (the whole build, read-write — the
        probes write their scratch files and databases into it);
      * a specific directory or file under the system temp dir, which is where
        the harness puts its throwaway copies — never the temp root itself.

    `strings` (the arguments and environment values) used to earn mounts too.
    They can hold text a generated program printed, so an error message naming
    another build got that build mounted read-write (security scan 2026-12-29).
    They are only looked at now to log a path that will not exist inside.
    Names starting with a dot (`.project_memory`, `.quarantine`) are the
    platform's own and are never mounted.

    Anything else a call mentions — the repository, `.env`, the platform's
    venv, a home directory — is never mounted, and stays an untranslated host
    path that does not exist in the container, so the program fails visibly
    instead of being handed more of the host.
    """
    out = _output_dir()
    tmp = Path(tempfile.gettempdir()).resolve()
    plan = _Plan()
    plan.map(out, _container_path(out, "/work/out"))

    paths = [Path(p).resolve() for p in (cwd, *scratch, project) if p is not None]

    temp_mounts: list[Path] = []
    for p in paths:
        if _inside(p, out):
            rel = Path(os.path.relpath(p, out))
            if rel.parts and not rel.parts[0].startswith("."):
                root = out / rel.parts[0]
                if root.is_dir() and all(_key(str(root)) != _key(str(r)) for r in plan.projects):
                    plan.projects.append(root)
        elif _inside(p, tmp) and _key(str(p)) != _key(str(tmp)):
            # Mount the harness's WHOLE temp entry (the `cli_smoke_xxx` dir
            # mkdtemp made, or the probe file mkstemp made), not the deepest
            # path the call named. The first version mounted `…/sample_data`
            # itself, which made it a mount root sitting on the read-only
            # /work — and a generated renamer that renamed its target
            # directory onto itself (a no-op anywhere else) got EROFS, a
            # verified build read as failed. Still never the temp root.
            top = tmp / Path(os.path.relpath(p, tmp)).parts[0]
            if top.name.startswith("."):
                continue
            if top.exists() and not any(_inside(top, m) for m in temp_mounts):
                temp_mounts = [m for m in temp_mounts if not _inside(m, top)] + [top]

    for root in plan.projects:
        cont = _container_path(root, f"/work/out/{root.name}")
        plan.mounts.append((root, cont, False))
        plan.map(root, cont)
    for i, m in enumerate(temp_mounts):
        cont = _container_path(m, f"/work/t{i}" if m.is_dir() else f"/work/f{i}/{m.name}")
        plan.mounts.append((m, cont, False))
        plan.map(m, cont)
    for p in _candidates(strings):
        if ((_inside(p, out) or _inside(p, tmp))
                and _key(str(p)) not in (_key(str(out)), _key(str(tmp)))
                and not any(_inside(p, host) for host, _c, _r in plan.mounts)):
            logger.warning(f"🔒 {str(p)[:200]} is named by a sandbox call but was "
                           "not passed as project, cwd or scratch: not mounted")
    return plan


def _replace_python(text: str, python: str) -> str:
    """The platform's interpreter path -> the container's interpreter."""
    flags = re.IGNORECASE if _IS_WINDOWS else 0
    for variant in {sys.executable, sys.executable.replace("\\", "/")}:
        text = re.sub(re.escape(variant), lambda _m: python, text, flags=flags)
    return text


# ── Per-build environments ───────────────────────────────────────────────────

def _build_root(path: str | os.PathLike) -> Path:
    """
    The top-level build folder a path belongs to (itself if outside OUTPUT_DIR).

    One build, one environment: a caller naming a subfolder of a build must get
    the same environment as every other call for that build — the first version
    keyed on whatever it was handed, so `generated_tests` naming a nested folder
    got a second environment, and cleanup missed it.
    """
    p = Path(path).resolve()
    out = _output_dir()
    if _inside(p, out) and _key(str(p)) != _key(str(out)):
        return out / Path(os.path.relpath(p, out)).parts[0]
    return p


def env_volume_name(project_root: str | os.PathLike) -> str:
    root = _build_root(project_root)
    slug = re.sub(r"[^a-z0-9_.-]", "-", root.name.lower())[:40].strip("-.") or "build"
    digest = hashlib.sha1(_key(str(root)).encode("utf-8")).hexdigest()[:8]
    return f"aia-env-{slug}-{digest}"


def _requirements(root: Path) -> list[Path]:
    return [p for p in (root / "requirements.txt", root / "backend" / "requirements.txt")
            if p.is_file()]


# ── Installing packages ──────────────────────────────────────────────────────
#
# Two containers, so that nothing a build could have written ever runs with a
# network (security scan 2026-12-29: a `venv/bin/npm` planted by one run was
# executed, online, by the next install):
#
#   1. DOWNLOAD — network on, no build folder. The IMAGE's own pip (`-I`, no
#      user or environment config) saves wheels into /env/.wheels. Nothing in
#      /env is executed.
#   2. INSTALL — no network. The build's venv installs from those files.
#
# Requirements arrive as arguments, already filtered on the host
# (`tools/requirements_filter`: no URL, path or option line), and
# `PIP_SAFE_FLAGS` allows wheels from PyPI only, so no `setup.py` runs either.
#
# One unresolvable line (a hallucinated package, an impossible pin) fails a
# whole-set install; the pipeline has always installed what it can and let the
# Debugger see the rest as a missing import, so both steps fall back to line by
# line, and the install step reports what could not be installed.
#
# `/env/.v2`: environments made before generated code lost write access to them
# cannot be trusted, so they are emptied once and rebuilt.
_PRELUDE = r"""
import json, os, shutil, subprocess, sys
def drop(p):
    if os.path.isdir(p) and not os.path.islink(p):
        shutil.rmtree(p)
    elif os.path.lexists(p):
        os.unlink(p)
if not os.path.exists("/env/.v2"):
    for name in os.listdir("/env"):
        drop("/env/" + name)
    open("/env/.v2", "w").close()
wheels = "/env/.wheels"
"""

# argv: n_flags, flags..., reqs...
_DOWNLOAD_SCRIPT = _PRELUDE + r"""
n = int(sys.argv[1])
flags, reqs = sys.argv[2:2 + n], sys.argv[2 + n:]
drop(wheels)
os.mkdir(wheels)
pip = [sys.executable, "-I", "-m", "pip", "--isolated", "download",
       "--disable-pip-version-check", "--no-cache-dir", "-q", "-d", wheels, *flags]
if reqs and subprocess.run(pip + reqs).returncode != 0:
    for line in reqs:
        subprocess.run(pip + [line])
print("SANDBOX-WHEELS-READY")
"""

# argv: digest ('' = leave the ready marker alone), reqs...
_SETUP_SCRIPT = _PRELUDE + r"""
digest, reqs = sys.argv[1], sys.argv[2:]
venv = "/env/venv"
if not os.path.exists(venv + "/bin/python"):
    subprocess.run([sys.executable, "-m", "venv", "--system-site-packages", venv], check=True)
pip = [venv + "/bin/python", "-m", "pip", "--isolated", "install",
       "--disable-pip-version-check", "--no-cache-dir", "-q", "--no-input",
       "--no-index", "--only-binary=:all:"]
if os.path.isdir(wheels):
    pip += ["--find-links", wheels]
failed = []
if reqs and subprocess.run(pip + reqs).returncode != 0:
    for line in reqs:
        if len(reqs) == 1 or subprocess.run(pip + [line]).returncode != 0:
            failed.append(line)
drop(wheels)
if digest:
    json.dump({"failed": failed}, open("/env/.install_report.json", "w"))
    open("/env/.ready", "w").write(digest)
print("SANDBOX-ENV-READY", json.dumps(failed))
"""


def _mb(name: str, default: int) -> int:
    try:
        return max(1, int(os.getenv(name, str(default)))) * 1024 * 1024
    except ValueError:
        return default * 1024 * 1024


class _DiskGuard:
    """
    Stops a container before it fills the disk (security scan 2026-12-29).

    Memory, CPU and processes are limited by Docker; the space a program takes
    in its own build folder is not, and that folder is on the same disk as the
    platform's database. So the free space is watched while the container runs,
    and the container is killed under `SANDBOX_MIN_FREE_MB`.
    """

    def __init__(self, name: str) -> None:
        self._name = name
        self._floor = _mb("SANDBOX_MIN_FREE_MB", 1024)
        self._stop = threading.Event()
        self.tripped = False

    def _free(self) -> int:
        import shutil
        try:
            return shutil.disk_usage(_output_dir()).free
        except OSError:
            return self._floor                      # cannot tell: do not kill

    def _watch(self) -> None:
        while not self._stop.wait(1.0):
            if self._free() < self._floor:
                self.tripped = True
                logger.error(f"🛑 The disk is nearly full: stopping {self._name}")
                try:
                    _docker(["kill", self._name], timeout=30)
                except Exception:
                    pass
                return

    def __enter__(self) -> "_DiskGuard":
        if self._free() < self._floor:
            raise SandboxError("the disk is nearly full; not starting a container")
        threading.Thread(target=self._watch, daemon=True).start()
        return self

    def __exit__(self, kind, _exc, _tb) -> None:
        self._stop.set()
        if self.tripped and kind is None:
            raise SandboxError("stopped: the disk was nearly full")


def _install_network() -> tuple[str, dict[str, str]]:
    """
    `(network, environment)` for the containers that download packages.

    `SANDBOX_INSTALL_NETWORK` names a Docker network with no way out except
    `SANDBOX_INSTALL_PROXY`, which lets only the package registries through
    (docker/egress/proxy.py). Unset, for development, it is Docker's bridge.
    """
    network = os.getenv("SANDBOX_INSTALL_NETWORK", "").strip()
    if not network:
        return "bridge", {}
    proxy = os.getenv("SANDBOX_INSTALL_PROXY", "").strip()
    if not re.fullmatch(r"[a-zA-Z0-9][\w.-]*", network) or not proxy:
        raise SandboxError("SANDBOX_INSTALL_NETWORK needs a network name and "
                           "SANDBOX_INSTALL_PROXY")
    return network, {k: proxy for k in ("HTTPS_PROXY", "https_proxy",
                                        "npm_config_https_proxy")}


#: Connects from an install container to what it must not reach.
_EGRESS_TEST = r"""
import socket
for host, port in (("169.254.169.254", 80), ("1.1.1.1", 443)):
    try:
        socket.create_connection((host, port), timeout=2).close()
        print("OPEN", host)
    except OSError:
        print("CLOSED", host)
"""


def check_egress() -> str:
    """
    What an install container can reach, checked rather than assumed.

    Raises when it reaches the cloud's metadata address, which hands out the
    machine's credentials, or (with an install network configured) anything
    besides the proxy.
    """
    locked = bool(os.getenv("SANDBOX_INSTALL_NETWORK", "").strip())
    r = _platform_container("egress", [_BASE_PYTHON, "-I", "-c", _EGRESS_TEST],
                            mounts=[], network=True, timeout=60,
                            what="the egress check")
    seen = (r.stdout or "").split()
    if len(seen) != 4:
        raise SandboxError(f"the egress check did not run: {(r.stderr or '')[-300:]}")
    reached = [seen[i + 1] for i in (0, 2) if seen[i] == "OPEN"]
    if "169.254.169.254" in reached or (locked and reached):
        raise SandboxError(f"install containers can reach {', '.join(reached)}; see "
                           "docs/OPERATIONS.md")
    return "registries only" if locked else "metadata address blocked"


def _platform_container(step: str, argv: list[str], *, mounts: list[str],
                        network: bool, timeout: float, what: str,
                        env: Mapping[str, str] | None = None,
                        workdir: str | None = None) -> subprocess.CompletedProcess:
    """Run one of THIS module's own scripts in a limited, named container."""
    name = f"aia-env-{step}-{uuid.uuid4().hex[:8]}"
    online, proxied = _install_network() if network else ("none", {})
    cmd = ["run", "--rm", *_runtime_args(), "--name", name, "--label", _LABEL,
           "--init", *_limits(), "--network", online]
    for m in mounts:
        cmd += ["--mount", m]
    if workdir:
        cmd += ["-w", workdir]
    for k, v in {"HOME": "/tmp", "PIP_CONFIG_FILE": "/dev/null", **proxied,
                 **(env or {})}.items():
        cmd += ["-e", f"{k}={v}"]
    try:
        with _DiskGuard(name):
            return _docker([*cmd, IMAGE, *argv], timeout=timeout)
    except BaseException as e:
        # Killing the CLI leaves the container installing packages, with the
        # network on, for as long as it likes. Stop it, and turn a timeout into
        # SandboxError so the verifier reports `not_run` rather than a raw
        # TimeoutExpired escaping the harness.
        try:
            _docker(["kill", name], timeout=30)
        except Exception:
            pass
        if isinstance(e, subprocess.TimeoutExpired):
            raise SandboxError(f"{what} timed out") from e
        raise


def _install(vol: str, label: str, reqs: list[str], *, digest: str,
             timeout: float, download: bool = True) -> tuple[list[str], str]:
    """Download then install `reqs` into `vol`: `(failed, what pip said)`."""
    from tools.requirements_filter import PIP_SAFE_FLAGS
    what = f"preparing the environment for {label}"
    mounts = [f"type=volume,source={vol},target=/env"]
    said = ""
    if reqs and download:
        got = _platform_container(
            "fetch", [_BASE_PYTHON, "-I", "-c", _DOWNLOAD_SCRIPT,
                      str(len(PIP_SAFE_FLAGS)), *PIP_SAFE_FLAGS, *reqs],
            mounts=mounts, network=True, timeout=timeout, what=what)
        said = got.stderr or ""
        # Not fatal here: what is missing fails in the install step, by name.
        if got.returncode != 0:
            logger.warning(f"🐳 {label}: downloading packages failed: {said[-300:]}")
    setup = _platform_container(
        "setup", [_BASE_PYTHON, "-I", "-c", _SETUP_SCRIPT, digest, *reqs],
        mounts=mounts, network=False, timeout=timeout, what=what)
    if "SANDBOX-ENV-READY" not in (setup.stdout or ""):
        raise SandboxError(f"could not prepare the environment for {label}: "
                           f"{(setup.stderr or setup.stdout or '')[-600:]}")
    try:
        failed = json.loads(setup.stdout.split("SANDBOX-ENV-READY", 1)[1].strip() or "[]")
    except ValueError:
        failed = list(reqs)
    return failed, said + (setup.stderr or "")


def install_packages(project: str | os.PathLike, reqs: Sequence[str], *,
                     timeout: float = 300) -> subprocess.CompletedProcess:
    """
    Add packages to a build's own environment (docker backend).

    The way to install on Docker: `run()` has no network there. Every entry
    must already have passed `requirements_filter` or `_SAFE_REQUIREMENT`.
    """
    wanted = [str(r) for r in reqs]
    if any(not r or r.startswith("-") for r in wanted):
        raise SandboxError("an option is not a package requirement")
    root = _build_root(project)
    vol = ensure_env(root)
    with _env_locks[vol]:
        # Usually everything is already there; ask without a network first.
        failed, said = _install(vol, root.name, wanted, digest="",
                                timeout=timeout, download=False)
        if failed:
            failed, said = _install(vol, root.name, wanted, digest="", timeout=timeout)
    return subprocess.CompletedProcess(["pip", "install", *wanted],
                                       1 if failed else 0, "", said if failed else "")


_NPM_REGISTRY = "https://registry.npmjs.org/"
_NPM_ADD = re.compile(r"(?:@[a-z0-9][\w.~-]*/)?[a-z0-9][\w.~-]*(?:@[\w.^~<>=*-]+)?",
                      re.IGNORECASE)
_NPM_FLAGS = frozenset({"--legacy-peer-deps", "--force"})
#: argv is how the manifest travels, and Windows caps a command line at 32K.
_MAX_MANIFEST = 20_000

# $1 = the manifest; the rest are npm's arguments.
_NPM_FETCH_SCRIPT = (
    'set -e; cd /home/node; mkdir -p app; cd app; printf %s "$1" > package.json; '
    'shift; npm install "$@" >&2; echo SANDBOX-NPM-READY; cat package.json')
_NPM_COPY_SCRIPT = (
    'set -e; rm -rf node_modules package-lock.json; '
    '[ ! -d /fetched/app/node_modules ] || cp -a /fetched/app/node_modules node_modules; '
    '[ ! -f /fetched/app/package-lock.json ] || cp /fetched/app/package-lock.json .')


def npm_install(frontend_dir: str | os.PathLike, packages: Sequence[str] = (), *,
                dev: bool = False, flags: Sequence[str] = (),
                timeout: float = 300) -> subprocess.CompletedProcess:
    """
    `npm install` for a build's frontend (docker backend).

    npm reads far more than package.json from the folder it runs in: a
    generated `.npmrc` can name the program npm uses as `git`, which then runs
    with the network on whatever `--ignore-scripts` says. So npm never sees the
    build. It runs in an empty folder on a throwaway volume, given only the
    registry dependencies of package.json (`filter_package_json`), and a second
    container with no network copies `node_modules` into the build.
    """
    from tools.build_files import read_text_confined
    from tools.requirements_filter import NPM_SAFE_FLAGS, filter_package_json

    bad = [p for p in packages if not _NPM_ADD.fullmatch(p)]
    bad += [f for f in flags if f not in _NPM_FLAGS]
    if bad:
        raise SandboxError(f"not an npm registry package: {bad[0][:80]!r}")
    front = Path(frontend_dir).resolve()
    root = _build_root(front)
    text = read_text_confined(front, front / "package.json")
    if text is None:
        text = "{}"
    manifest, dropped = filter_package_json(text)
    if dropped:
        logger.warning(f"🐳 {root.name}: left out of npm install: {'; '.join(dropped[:3])}")
    body = json.dumps(manifest)
    if len(body) > _MAX_MANIFEST:
        raise SandboxError("package.json is too large to install from")
    plan = _plan([], front, None)
    where = plan.container_for(str(front))
    if not plan.mounts or where is None:
        raise SandboxError(f"{front} is not inside a build")

    ensure_image()
    _runtime_args()
    what = f"installing npm packages for {root.name}"
    vol = f"aia-npm-{uuid.uuid4().hex[:12]}"
    made = _docker(["volume", "create", "--label", "aiautonomous.npm=1", vol], timeout=30)
    if made.returncode != 0:
        raise SandboxError(f"{what}: {(made.stderr or '')[-300:]}")
    try:
        args = [*packages, *(["--save-dev"] if dev and packages else []), *flags,
                *NPM_SAFE_FLAGS, "--no-audit", "--no-fund", "--silent",
                f"--registry={_NPM_REGISTRY}"]
        # Mounted over the image's own /home/node, so the volume starts out
        # owned by the user npm runs as.
        got = _platform_container(
            "npm", ["sh", "-c", _NPM_FETCH_SCRIPT, "sh", body, *args],
            mounts=[f"type=volume,source={vol},target=/home/node"],
            network=True, timeout=timeout, what=what,
            env={"HOME": "/home/node", "npm_config_userconfig": "/dev/null"})
        if got.returncode != 0 or "SANDBOX-NPM-READY" not in (got.stdout or ""):
            return subprocess.CompletedProcess(
                ["npm"], got.returncode or 1, "", got.stderr or "npm failed")
        copied = _platform_container(
            "copy", ["sh", "-c", _NPM_COPY_SCRIPT],
            mounts=[f"type=volume,source={vol},target=/fetched,readonly",
                    *(f"type=bind,source={h},target={c}" for h, c, _r in plan.mounts)],
            network=False, timeout=timeout, what=what, workdir=where)
        if copied.returncode != 0:
            return subprocess.CompletedProcess(
                ["npm"], copied.returncode, "", copied.stderr or "")
        if packages:
            _record_npm_packages(
                front, text, json.loads(got.stdout.split("SANDBOX-NPM-READY", 1)[1]),
                packages, "devDependencies" if dev else "dependencies")
        return subprocess.CompletedProcess(["npm"], 0, "", got.stderr or "")
    finally:
        try:
            _docker(["volume", "rm", "-f", vol], timeout=60)
        except Exception as e:
            logger.warning(f"could not remove {vol}: {e}")


def _record_npm_packages(front: Path, text: str, installed: dict,
                         packages: Sequence[str], section: str) -> None:
    """Write what `npm install <packages>` added into the build's package.json."""
    from tools.build_files import confined, write_text_nofollow
    try:
        pkg = json.loads(text)
        if not isinstance(pkg, dict):
            return
    except ValueError:
        return
    if not isinstance(pkg.get(section), dict):
        pkg[section] = {}
    for spec in packages:
        name = spec[0] + spec[1:].split("@", 1)[0]
        if name in installed.get(section, {}):
            pkg[section][name] = installed[section][name]
    write_text_nofollow(confined(front, "package.json"),
                        json.dumps(pkg, indent=2, ensure_ascii=False) + "\n", root=front)


def ensure_env(project_root: str | os.PathLike) -> str:
    """
    The build's own Python environment, created and installed if needed.

    A Docker volume holding a venv made with --system-site-packages (so it sees
    the image's harness packages) plus the project's requirements. Rebuilt when
    its requirements change; reused otherwise, including across processes.
    """
    ensure_image()
    # The runtime is checked FIRST: a refusal after `volume create` but before
    # the chown left a root-owned volume that broke every later run of the
    # build, even once the runtime was fixed (found by test_phase39 §7).
    _runtime_args()
    root = _build_root(project_root)
    vol = env_volume_name(root)
    from tools.build_files import read_text_confined
    reqs = _requirements(root)
    digest = hashlib.sha256(
        (IMAGE + "\0v2\0" + "\0".join(
            read_text_confined(root, p, errors="ignore") or "" for p in reqs)
         ).encode("utf-8")
    ).hexdigest()

    with _env_locks_guard:
        lock = _env_locks.setdefault(vol, threading.Lock())
    with lock:
        if _env_ready.get(vol) == digest:
            return vol
        if _docker(["volume", "inspect", vol], timeout=30).returncode != 0:
            _docker(["volume", "create", "--label", "aiautonomous.env=1",
                     "--label", f"aiautonomous.project={root.name}", vol], timeout=30)
            _drop_at_exit_if_temporary(root, vol)
            # A new volume is root-owned; the sandbox runs as uid 1000.
            _docker(["run", "--rm", *_runtime_args(), "-u", "0",
                     "--mount", f"type=volume,source={vol},target=/env",
                     IMAGE, "chown", "1000:1000", "/env"], timeout=120)
        marker = _docker(["run", "--rm", *_runtime_args(), "--network", "none",
                          "--mount", f"type=volume,source={vol},target=/env",
                          IMAGE, "cat", "/env/.ready"], timeout=60)
        if marker.returncode == 0 and marker.stdout.strip() == digest:
            _env_ready[vol] = digest
            return vol

        from tools.requirements_filter import filter_files
        wanted, refused = filter_files(reqs)
        if refused:
            logger.warning(f"🐳 {root.name}: refused {len(refused)} requirement "
                           f"line(s) before installing: {'; '.join(refused[:3])}")
        logger.info(f"🐳 Preparing the environment for {root.name} "
                    f"({len(reqs)} requirements file(s), {len(wanted)} package(s)) …")
        failed, _said = _install(
            vol, root.name, wanted, digest=digest,
            timeout=float(os.getenv("SANDBOX_ENV_TIMEOUT", "1200")))
        if failed:
            logger.warning(f"🐳 {root.name}: could not install {failed}")
        _env_ready[vol] = digest
        return vol


#: Environments this process created for projects in the system temp dir.
_temporary_envs: set[str] = set()
_temporary_envs_lock = threading.Lock()
_atexit_registered = False


def _is_temporary(root: Path) -> bool:
    try:
        root.resolve().relative_to(Path(tempfile.gettempdir()).resolve())
        return True
    except (ValueError, OSError):
        return False


def _drop_at_exit_if_temporary(root: Path, vol: str) -> None:
    """
    Remove, when this process exits, an environment made for a throwaway project.

    Phase 27.5, found by counting: a volume's name hashes the project's full
    path, and every test run puts its fixtures in a fresh temp dir, so each run
    made new volumes that nothing ever removed. On 2026-09-19 the count went
    from 213 to 413 in one day: 226 from one test_phase31 fixture (`js_proj`),
    and the rest from test_phase27's. Real builds live in OUTPUT_DIR, never in
    the temp dir, so a temp project's environment can only belong to a test,
    a mutation child or a probe, and it cannot outlive the process that made it.
    """
    global _atexit_registered
    if not _is_temporary(root):
        return
    with _temporary_envs_lock:
        _temporary_envs.add(vol)
        if not _atexit_registered:
            import atexit
            atexit.register(drop_temporary_envs)
            _atexit_registered = True


def drop_temporary_envs() -> int:
    """Remove every temp-project environment this process created. Never raises."""
    with _temporary_envs_lock:
        vols = sorted(_temporary_envs)
        _temporary_envs.clear()
    for vol in vols:
        _env_ready.pop(vol, None)
        try:
            _docker(["volume", "rm", "-f", vol], timeout=60)
        except Exception:
            pass
    return len(vols)


def drop_env(project_root: str | os.PathLike) -> None:
    """Delete a build's environment volume. A no-op on the local backend."""
    if backend() != "docker":
        return
    vol = env_volume_name(project_root)
    _env_ready.pop(vol, None)
    try:
        _docker(["volume", "rm", "-f", vol], timeout=60)
    except Exception:
        pass


# ── One call ──────────────────────────────────────────────────────────────────

def _docker_run(args, *, timeout, cwd, env_extra, shell, network, project,
                image=None, scratch=(), **kwargs):
    if network:
        raise SandboxError("a container that holds a build never gets a network; "
                           "use install_packages() or npm_install()")
    if project is not None and _key(str(Path(project).resolve())) == _key(str(_output_dir())):
        project = None     # the folder that holds every build is not a build
    _runtime_args()        # refuse before ANY container or volume is made
    ensure_image(image)
    strings = [args] if isinstance(args, str) else [str(a) for a in args]
    plan = _plan(strings + [str(v) for v in env_extra.values()], cwd, project, scratch)

    primary = _build_root(project) if project is not None else (
        plan.projects[0] if plan.projects else None)
    vol = ensure_env(primary) if primary is not None and primary.is_dir() else None
    python = _ENV_PYTHON if vol else _BASE_PYTHON

    def tr(text: str) -> str:
        return plan.translate(_replace_python(text, python))

    new_args = tr(args) if isinstance(args, str) else [tr(str(a)) for a in args]

    env = {"HOME": "/tmp", "LANG": "C.UTF-8", "PYTHONIOENCODING": "utf-8"}
    if vol:
        env.update(PATH=_ENV_PATH, npm_config_cache="/tmp/.npm",
                   PIP_DISABLE_PIP_VERSION_CHECK="1")
    for name, value in env_extra.items():
        value = str(value)
        if name in ("PYTHONPATH", "NODE_PATH"):
            value = ":".join(tr(part) for part in value.split(os.pathsep) if part)
        else:
            value = tr(value)
        env[name] = value

    workdir = "/tmp"
    if cwd is not None:
        resolved = Path(cwd).resolve()
        # An unmounted cwd would have to be created on a read-only root.
        if any(_inside(resolved, host) for host, _c, _r in plan.mounts):
            workdir = plan.container_for(str(resolved)) or "/tmp"

    name = f"aia-sbx-{uuid.uuid4().hex[:12]}"
    cmd = ["docker", "run", "--rm", *_runtime_args(), "--name", name, "--label", _LABEL, "--init",
           *_limits(), "--network", "none", "-w", workdir]
    if (image or IMAGE) == WEB_IMAGE:
        # Chromium writes its shared memory here; Docker's default 64m makes
        # it crash on a real page. Only the browser image pays for it.
        cmd += ["--shm-size=512m"]
    for host, cont, readonly in plan.mounts:
        cmd += ["--mount", f"type=bind,source={host},target={cont}"
                + (",readonly" if readonly else "")]
    if vol:
        # Read-only: a program that could write here could leave something for
        # the next call, or the next install, to run.
        cmd += ["--mount", f"type=volume,source={vol},target=/env,readonly"]
    for k, v in env.items():
        cmd += ["-e", f"{k}={v}"]
    cmd.append(image or IMAGE)
    cmd += ["sh", "-c", new_args] if shell else new_args

    # The container speaks UTF-8; decoding it with the Windows locale would
    # turn a legitimate character into a UnicodeDecodeError in the harness.
    if kwargs.get("text") and "encoding" not in kwargs:
        kwargs["encoding"] = "utf-8"
        kwargs.setdefault("errors", "replace")

    try:
        with _DiskGuard(name):
            proc = subprocess.run(cmd, timeout=timeout, **kwargs)
    except BaseException:
        # Killing the docker CLI does not stop the container. Stop it here, or
        # a generated program that never exits keeps running after the harness
        # has given up on it. ANY exception, not only a timeout: a Ctrl-C, a
        # worker thread torn down mid-call or an OSError left `aia-sbx-*`
        # running with nothing left to kill it.
        # `rm -f` as well: the clean-up below must not race a program that is
        # still running and can put its link back.
        for stop in (["kill", name], ["rm", "-f", name]):
            try:
                _docker(stop, timeout=30)
            except Exception:
                pass
        raise
    finally:
        # The program may have planted symlinks in what it could write. On a
        # POSIX host its paths are the host's, so a link out of the build is a
        # link to the host's files; see tools/build_files.py. FIFOs, sockets
        # and device nodes go too: a FIFO hangs the first host-side reader.
        #
        # FAIL CLOSED (security scan 2026-12-29). A folder that could not be
        # checked was logged and served anyway, and generated code can arrange
        # that (`chmod 0311 .`, or folders nested past the recursion limit), so
        # its link to the server's environment reached the ZIP. It is moved out
        # of reach instead, and the call fails.
        from tools.build_files import delete_tree, purge_unsafe, quarantine
        unchecked = []
        oversize = []
        for host, _cont, readonly in plan.mounts:
            if not readonly and Path(host).is_dir():
                sizes: dict = {}
                try:
                    purge_unsafe(host, sizes)
                    if (sizes.get("files", 0) > _mb("SANDBOX_MAX_BUILD_MB", 300)
                            or sum(sizes.values()) > _mb("SANDBOX_MAX_TOTAL_MB", 1500)):
                        # Deleted, not set aside: the space is the problem.
                        logger.error(f"🛑 {host} grew to {sizes}: deleting it")
                        oversize.append(Path(host).name)
                        moved = quarantine(host)
                        if moved:
                            delete_tree(moved)
                except Exception as e:
                    logger.error(f"🔒 {host} could not be checked: "
                                 f"{type(e).__name__}: {e}")
                    quarantine(host)
                    unchecked.append(Path(host).name)
        if oversize:
            raise SandboxError(f"{', '.join(oversize)} grew past the size limit "
                               "during the run and was deleted")
        if unchecked:
            raise SandboxError(f"{', '.join(unchecked)} could not be checked after "
                               "the run and was removed")
    err = proc.stderr
    if isinstance(err, bytes):
        err = err.decode("utf-8", "replace")
    if proc.returncode == 125 and "docker:" in (err or ""):
        # 125 is docker's own failure, before anything generated ran. Reporting
        # it as the program's exit code would be the harness failing the build.
        raise SandboxError(f"docker could not start the sandbox: {err.strip()[-400:]}")
    proc.args = args
    return proc
