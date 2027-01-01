"""
tools/spa_smoke.py — build a React app and open it in a real browser (27.9).

The last and largest shape of Phase 27. `vite build` succeeding proves the code
compiles, which is not the same as the page working: a React app that builds
perfectly can still throw on its first render, or fetch an endpoint the backend
never had. So this check does what a user does:

1. **Install offline.** The scaffold's dependencies are baked into the browser
   image (`/opt/scaffold/node_modules`, Phase 27.8) — a container has no
   network, and the scaffold is platform-owned and pinned, so the cache always
   matches.
2. **`vite build`.** A failure is a finding, with the first error.
3. **Serve `dist`**, and boot the project's FastAPI/Flask backend when it has
   one, proxying `/api` to it exactly as `vite.config.js` does in development.
4. **Open the page in Chromium** and collect uncaught errors, console errors,
   failed requests and 5xx responses. Then click every visible button once and
   collect again.

Runs in `aiautonomous-sandbox-web:1` (1.51 GB, browser included); every other
shape keeps the 425 MB default image. It EXECUTES the app, so it is in
`EXECUTING_CHECKS`. Never raises.
"""
from __future__ import annotations

import json
from tools.build_files import write_text_nofollow
import logging
import subprocess
import sys
from pathlib import Path

import config
from tools import sandbox
from tools.build_shape import detect_shapes
from tools.verification import VerificationOutcome

logger = logging.getLogger(__name__)

CHECK = "spa_smoke"
#: The whole harness: install, build, boot, load, click.
HARNESS_TIMEOUT = 900
_MARKER = "<<<SPA_JSON>>>"

_HARNESS = r'''
import json, os, subprocess, sys, threading, time, urllib.request, urllib.error, urllib.parse
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer

result = {"built": False, "build_error": "", "served": False, "page": {},
          "problems": [], "clicked": 0, "backend": "", "error": ""}
HERE = os.path.realpath(os.getcwd())
FRONTEND = os.path.realpath(sys.argv[1])
BACKEND_ENTRY = sys.argv[2] if len(sys.argv) > 2 else ""

def emit():
    sys.stdout.write("__MARKER__" + json.dumps(result))
    sys.stdout.flush()

def rel(path):
    try:
        p = os.path.realpath(path)
        return os.path.relpath(p, HERE).replace(os.sep, "/") if p.startswith(HERE) else path
    except Exception:
        return path

# ── 1. dependencies, offline ────────────────────────────────────────────────
CACHE = "/opt/scaffold/node_modules"
modules = os.path.join(FRONTEND, "node_modules")
LINKED = False
if not os.path.isdir(modules):
    if os.path.isdir(CACHE):
        try:
            os.symlink(CACHE, modules)
            LINKED = True
        except OSError as e:
            result["error"] = "could not link the dependency cache: %s" % e
            emit(); sys.exit(0)
    else:
        result["error"] = "no dependency cache in this image and no node_modules"
        emit(); sys.exit(0)

def cleanup():
    # The link points INSIDE the container. Left behind, it is a broken link
    # on the host, and the next check crashes walking the project (WinError
    # 1920, found by the corpus on 2026-09-20).
    if LINKED:
        try:
            os.unlink(modules)
        except OSError:
            pass

_emit = emit

def emit():
    cleanup()
    _emit()

# ── 2. build ────────────────────────────────────────────────────────────────
command = ["node", os.path.join(modules, "vite", "bin", "vite.js"), "build"]
if LINKED:
    # Vite 6 loads its config through a temporary file in node_modules, which
    # here is a link into the read-only image: every app would "not build".
    # `runner` loads it without writing. Vite 5 has no such option.
    try:
        with open(os.path.join(modules, "vite", "package.json"), encoding="utf-8") as f:
            if int(json.load(f)["version"].split(".")[0]) >= 6:
                command += ["--configLoader", "runner"]
    except (OSError, ValueError, KeyError):
        pass
build = subprocess.run(
    command,
    cwd=FRONTEND, capture_output=True, text=True, timeout=420)
if build.returncode != 0:
    out = (build.stderr or "") + (build.stdout or "")
    # esbuild prints absolute paths, which on Docker are container paths
    # (/work/out/...). Say where the file is in the PROJECT.
    out = out.replace(HERE + os.sep, "").replace(HERE + "/", "")
    result["build_error"] = out.strip()[-1200:]
    emit(); sys.exit(0)
result["built"] = True

dist = os.path.join(FRONTEND, "dist")
if not os.path.isfile(os.path.join(dist, "index.html")):
    result["build_error"] = "vite build wrote no dist/index.html"
    emit(); sys.exit(0)

# ── 3. the backend, when there is one ───────────────────────────────────────
backend_port = 8111
backend_proc = None
if BACKEND_ENTRY:
    module = os.path.splitext(os.path.basename(BACKEND_ENTRY))[0]
    cwd = os.path.dirname(os.path.realpath(BACKEND_ENTRY)) or HERE
    for attr in ("app", "application"):
        backend_proc = subprocess.Popen(
            [sys.executable, "-m", "uvicorn", "%s:%s" % (module, attr),
             "--host", "127.0.0.1", "--port", str(backend_port), "--log-level", "warning"],
            cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        for _ in range(60):
            time.sleep(0.5)
            if backend_proc.poll() is not None:
                break
            try:
                urllib.request.urlopen("http://127.0.0.1:%d/" % backend_port, timeout=2)
                break
            except urllib.error.HTTPError:
                break
            except Exception:
                continue
        if backend_proc.poll() is None:
            result["backend"] = "%s:%s" % (module, attr)
            break
        backend_proc = None
    if backend_proc is None:
        result["problems"].append({"kind": "backend", "text":
            "the backend at %s could not be started" % rel(BACKEND_ENTRY)})

# ── 4. serve dist, proxying /api to the backend like vite.config.js does ────
class Handler(SimpleHTTPRequestHandler):
    def __init__(self, *a, **k):
        super().__init__(*a, directory=dist, **k)

    def log_message(self, *a):
        pass

    def _proxy(self):
        url = "http://127.0.0.1:%d%s" % (backend_port, self.path)
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length) if length else None
        req = urllib.request.Request(url, data=body, method=self.command)
        for h in ("Content-Type", "Accept"):
            if self.headers.get(h):
                req.add_header(h, self.headers[h])
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                payload, status = r.read(), r.status
        except urllib.error.HTTPError as e:
            payload, status = e.read(), e.code
        except Exception as e:
            payload, status = str(e).encode(), 502
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def do_GET(self):
        if self.path.startswith("/api"):
            return self._proxy()
        return super().do_GET()

    def do_POST(self):
        return self._proxy() if self.path.startswith("/api") else self.send_error(405)

    def do_PUT(self):
        return self._proxy() if self.path.startswith("/api") else self.send_error(405)

    def do_DELETE(self):
        return self._proxy() if self.path.startswith("/api") else self.send_error(405)

    # Without it this proxy answered every PATCH itself with http.server's
    # "501 Unsupported method", and the finding blamed the BACKEND: row 7
    # `d8407bd3` (2026-09-29) serves PATCH /api/tasks/{id} correctly.
    def do_PATCH(self):
        return self._proxy() if self.path.startswith("/api") else self.send_error(405)

server =ThreadingHTTPServer(("127.0.0.1", 0), Handler)
port = server.server_address[1]
threading.Thread(target=server.serve_forever, daemon=True).start()
result["served"] = True

# ── 5. the browser ──────────────────────────────────────────────────────────
try:
    from playwright.sync_api import sync_playwright
except Exception as e:
    result["error"] = "playwright is not available: %s" % e
    emit(); sys.exit(0)

quiet = False          # set once the page's own behaviour has been judged

def record(kind, text, where=""):
    if quiet:
        return
    result["problems"].append({"kind": kind, "text": str(text)[:300], "where": where})

SAMPLES = {"number": "3", "range": None, "email": "sample@example.com",
           "url": "https://example.com", "date": "2030-01-15", "time": "10:30",
           "datetime-local": "2030-01-15T10:30", "month": "2030-01", "tel": "5550100"}
SKIP = ("checkbox", "radio", "hidden", "submit", "button", "reset", "color", "image")

def look(page):
    """The text on the page, and which view it is: its address and headings."""
    return page.evaluate("""() => ({
        text: document.body.innerText,
        view: location.href + '|' + [...document.querySelectorAll('h1,h2,h3')]
            .map(e => e.innerText).join('|')})""")

def submit_once(page):
    """Fill the first ordinary form, submit it once, and count its POSTs."""
    forms = page.locator("form:visible")
    for i in range(min(forms.count(), 3)):
        form = forms.nth(i)
        if form.locator("input[type=password], input[type=file]").count():
            continue
        fields = form.locator("input:visible, textarea:visible, select:visible")
        filled, typed = 0, []
        for j in range(min(fields.count(), 12)):
            field = fields.nth(j)
            tag = field.evaluate("e => e.tagName")
            kind = (field.get_attribute("type") or "text").lower()
            try:
                if tag == "SELECT":
                    if not field.input_value() and field.locator("option").count() > 1:
                        field.select_option(index=1, timeout=2000)
                elif kind not in SKIP and SAMPLES.get(kind, "") is not None:
                    value = SAMPLES.get(kind, "Sample %d" % (j + 1))
                    field.fill(value, timeout=2000)
                    filled += 1
                    if value.startswith("Sample "):
                        typed.append(value)
            except Exception:
                continue
        if not filled:
            continue
        sent, saved = [], []
        def on_request(r):
            if r.method == "POST":
                sent.append(urllib.parse.urlsplit(r.url).path)
        def on_answer(r):
            if r.request.method == "POST" and 200 <= r.status < 300:
                saved.append(r.url)
        page.on("request", on_request)
        page.on("response", on_answer)
        before = look(page)
        button = form.locator("button:visible:not([type=button]):not([type=reset]), "
                              "input[type=submit]:visible")
        if button.count():
            button.first.click(timeout=3000)
        else:
            form.locator("input:visible").first.press("Enter", timeout=3000)
        # The second save starts when the first is answered.
        page.wait_for_timeout(600)
        try:
            page.wait_for_load_state("networkidle", timeout=4000)
        except Exception:
            pass
        page.wait_for_timeout(400)
        page.remove_listener("request", on_request)
        page.remove_listener("response", on_answer)
        result["submitted"] = {"posts": sent[:10]}
        # Saved, and on the page only once it is reloaded? Asked of the exact
        # text typed, on the same view, so a message or a clock cannot count.
        hidden = [t for t in typed if t not in before["text"]]
        if len(sent) == 1 and saved and hidden:
            page.wait_for_timeout(1500)
            after = look(page)
            answers = []
            # A named function: Playwright cannot take a built-in method.
            def on_reload(r):
                answers.append(r)
            page.on("response", on_reload)
            page.reload(wait_until="networkidle", timeout=15000)
            page.wait_for_timeout(800)
            again = look(page)
            page.remove_listener("response", on_reload)
            if before["view"] == after["view"] == again["view"]:
                result["submitted"]["late"] = [
                    t for t in hidden
                    if t not in after["text"] and t in again["text"]]
            # Fetched by this very page and shown nowhere on it. Headings may
            # change with the first item, and a save can take the page down, so
            # the view is the same when its address and its form are back.
            if (before["view"].split("|")[0] == again["view"].split("|")[0]
                    and page.locator("form:visible").count() and len(hidden) == len(typed)):
                seen = page.evaluate("""() => document.body.innerText + ' ' +
                    [...document.querySelectorAll('input,textarea')]
                        .map(e => e.value).join(' ')""").lower()
                result["submitted"]["shown_checked"] = True
                if not any(t.lower() in seen for t in hidden):
                    for r in answers:
                        if r.request.method == "GET" and "/api" in r.url and r.ok:
                            body = r.text()
                            if all(t in body for t in hidden):
                                result["submitted"]["never"] = {
                                    "from": urllib.parse.urlsplit(r.url).path,
                                    "page": again["text"][:300]}
                                break
        return
    result["submitted"] = {"posts": []}

try:
    with sync_playwright() as p:
        browser = p.chromium.launch(channel="chromium-headless-shell",
                                    args=["--no-sandbox"])
        page = browser.new_page()

        def on_console(m):
            if m.type != "error":
                return
            text = m.text
            if text.startswith("Failed to load resource"):
                # The message says "404" and not of WHAT; the address is the
                # only part of it anyone can act on.
                url = (m.location or {}).get("url") or ""
                origin = "http://127.0.0.1:%d" % port
                if url and url not in text:
                    text += " at " + (url[len(origin):] if url.startswith(origin) else url)
            record("console", text)

        page.on("console", on_console)
        page.on("pageerror", lambda e: record("pageerror", e))
        # Chromium reports `requestfailed ... net::ERR_ABORTED` for a request
        # the server answered with an empty 204, right after its `response`.
        # The answer is kept beside the problem so `_judge` can tell them apart.
        answered = {}

        def on_response(r):
            answered[r.request] = r.status
            if r.status >= 500:
                record("response", "%s %s -> %d" % (r.request.method, r.url, r.status))

        def on_failed(r):
            if quiet:
                return
            record("request", "%s %s: %s" % (r.method, r.url, (r.failure or "")))
            result["problems"][-1]["answered"] = answered.get(r)

        page.on("requestfailed", on_failed)
        page.on("response", on_response)
        page.goto("http://127.0.0.1:%d/" % port, wait_until="networkidle", timeout=60000)
        page.wait_for_timeout(500)
        body = (page.inner_text("body") or "").strip()
        if len(body) < 40:
            # Data fetched on mount can land just after networkidle. Look once
            # more before recording what the page shows.
            page.wait_for_timeout(1500)
            body = (page.inner_text("body") or "").strip()
        result["page"] = {"title": page.title(), "text_length": len(body),
                          "text": body[:400]}
        buttons = page.locator("button:visible")
        for i in range(min(buttons.count(), 6)):
            try:
                buttons.nth(i).click(timeout=5000)
                result["clicked"] += 1
                page.wait_for_timeout(300)
            except Exception:
                continue
        page.wait_for_timeout(300)

        # One submit, one save. The clicks above press "Add" on an EMPTY form,
        # which stops at its own validation, so a form that saves and a parent
        # that saves it again was never seen. Made-up values may be refused, and
        # that says nothing about the app: only a repeated POST is reported.
        quiet = True
        try:
            submit_once(page)
        except Exception as e:
            result.setdefault("submitted", {})["error"] = str(e)[:200]
        browser.close()
except Exception as e:
    result["error"] = "the browser could not load the page: %s: %s" % (type(e).__name__, e)

server.shutdown()
if backend_proc is not None:
    try:
        backend_proc.terminate()
    except Exception:
        pass
emit()
'''.replace("__MARKER__", _MARKER)


def _frontend_dir(project_dir: Path) -> Path | None:
    """The Vite project: the shallowest package.json that is not a dependency."""
    best = None
    for path in sorted(project_dir.rglob("package.json")):
        if "node_modules" in path.parts:
            continue
        if best is None or len(path.parts) < len(best.parts):
            best = path
    return best.parent if best else None


def smoke_test_spa(root: str, timeout: int = HARNESS_TIMEOUT) -> VerificationOutcome:
    """Build a React app, serve it and open it. `root` is OUTPUT_DIR-relative."""
    try:
        project_dir = (Path(config.OUTPUT_DIR) / root).resolve()
    except Exception as e:
        return VerificationOutcome.not_run(CHECK, detail=f"cannot resolve project dir: {e}")
    if not project_dir.is_dir():
        return VerificationOutcome.not_run(CHECK, detail="project directory does not exist")

    shapes = detect_shapes(project_dir, rel_to=project_dir)
    frontend = _frontend_dir(project_dir)
    if not shapes.has_node_frontend or frontend is None:
        return VerificationOutcome.not_applicable(
            CHECK, shape=shapes.describe(),
            detail="this project has no npm frontend to build")

    package = frontend / "package.json"
    try:
        manifest = package.read_text(encoding="utf-8", errors="ignore")
    except Exception:
        manifest = ""
    if not (frontend / "index.html").is_file() or "vite" not in manifest:
        # Found by the corpus: two legacy builds have a package.json and no
        # Vite entry point, and this reported "does not build" about a project
        # it was never going to build.
        return VerificationOutcome.not_applicable(
            CHECK, shape=shapes.describe(),
            detail="this npm frontend is not a Vite app (no index.html beside "
                   "package.json, or vite is not a dependency)")

    entry = shapes.primary_web_entry
    backend_entry = str(project_dir / entry.path) if entry is not None else ""
    probe = project_dir / "_spa_probe.py"
    try:
        write_text_nofollow(probe, _HARNESS)
    except Exception as e:
        return VerificationOutcome.not_run(CHECK, shape=shapes.describe(),
                                           detail=f"could not write the probe: {e}")
    try:
        proc = sandbox.run(
            [sys.executable, str(probe), str(frontend), backend_entry],
            capture_output=True, text=True, timeout=timeout,
            cwd=str(project_dir), project=str(project_dir),
            image=sandbox.WEB_IMAGE,
            encoding="utf-8", errors="replace",
        )
    except subprocess.TimeoutExpired:
        return VerificationOutcome.failed(
            CHECK, [f"building and loading the app did not finish within {timeout}s"],
            shape=shapes.describe(), detail=f"timed out after {timeout}s",
        ).mark_fatal("the app never finished building and loading")
    except Exception as e:
        return VerificationOutcome.not_run(
            CHECK, shape=shapes.describe(),
            detail=f"the sandbox could not build the app: {type(e).__name__}: {e}"[:400])
    finally:
        try:
            probe.unlink()
        except Exception:
            pass

    raw = proc.stdout or ""
    if _MARKER not in raw:
        tail = (proc.stderr or raw or "no output").strip()[-300:]
        return VerificationOutcome.not_run(
            CHECK, shape=shapes.describe(),
            detail=f"the SPA probe produced no result: {tail}")
    payload = json.loads(raw.split(_MARKER, 1)[1])
    rel_front = frontend.relative_to(project_dir).as_posix() or "."
    return _judge(payload, rel_front, shapes.describe())


def comparable_with(parent_record, outcomes):
    """
    `outcomes` for the regression gate, without a finding the PARENT was never
    checked for.

    The submit-once check arrived on 2026-12-29. A version verified before it
    can hold a double save nobody looked for, and a refine that did not touch
    the form would then read as having broken it. The stored record keeps the
    finding; only the comparison leaves it out, and only while the parent's own
    record does not say it was checked.
    """
    try:
        ours = [o for o in outcomes or [] if isinstance(o, dict)
                and o.get("check") == CHECK and o.get("status") == "failed"
                and (o.get("evidence") or {}).get("submit_only")]
        if not ours:
            return outcomes
        parent = (json.loads(parent_record) if isinstance(parent_record, str)
                  else parent_record) or []
        for o in parent:
            if not isinstance(o, dict):
                o = o.to_dict()
            was = (o.get("evidence") or {}) if o.get("check") == CHECK else {}
            # The never-shown check is newer (2027-01-01) and has its own mark.
            if was.get("submit_checked") and (
                    was.get("shown_checked")
                    or not any(x["evidence"].get("never_shown") for x in ours)):
                return outcomes
        return [dict(o, status="verified") if o in ours else o for o in outcomes]
    except Exception:
        return outcomes


def _judge(payload: dict, frontend: str, shape: str) -> VerificationOutcome:
    """The verdict from the harness's record. Pure; test_phase27 drives it."""
    evidence = {"spa": payload, "frontend": frontend}
    if payload.get("error"):
        # The image, the cache or the browser — not the app.
        return VerificationOutcome.not_run(
            CHECK, shape=shape, evidence=evidence,
            detail=f"the app could not be exercised: {payload['error'][:300]}")

    if not payload.get("built"):
        # The line that says WHAT is wrong, not "Build failed in 135ms":
        # esbuild prints the diagnosis a line or two above that summary.
        lines = [line.strip() for line in
                 (payload.get("build_error") or "").splitlines() if line.strip()]
        # In ORDER of usefulness. esbuild prints the diagnosis
        # ("… ERROR: Expected ')' but found '}'", with file:line) above a
        # summary line ("Transform failed with 1 error:"), and a summary that
        # merely counts errors tells the reader nothing.
        tiers = (("Expected", "Unexpected", "Could not resolve", "is not defined",
                  "Missing", "Cannot find"),
                 ("ERROR",),
                 ("error", "failed"))
        detail = "no output"
        for words in tiers:
            match = next((line for line in lines
                          if any(w in line for w in words)), "")
            if match:
                detail = match
                break
        else:
            detail = lines[0] if lines else "no output"
        outcome = VerificationOutcome.failed(
            CHECK, [f"`{frontend}` does not build: {detail[:300]}"],
            shape=shape, detail="vite build failed", evidence=evidence)
        return outcome.mark_fatal("the React app does not build")

    findings: list[str] = []
    fatal = ""
    for problem in payload.get("problems", []):
        kind, text = problem.get("kind"), problem.get("text", "")
        if kind == "pageerror":
            findings.append(f"the page throws when it loads: {text}")
            fatal = fatal or "the React app throws as soon as it is opened"
        elif kind == "console":
            findings.append(f"the browser console reports an error: {text}")
        elif kind == "request":
            # Answered with "done, nothing to send back": that is a success,
            # not a failed request. Build `c5d82430` (2026-12-29) was delivered
            # as broken, after a repair pass, because its delete button worked.
            if problem.get("answered") in (204, 205) and "ERR_ABORTED" in text:
                continue
            findings.append(f"a request the page makes fails: {text}")
        elif kind == "response":
            findings.append(f"the backend answers the page with a server error: {text}")
        elif kind == "backend":
            findings.append(text)
            fatal = fatal or "the app's backend does not start"

    posts = (payload.get("submitted") or {}).get("posts") or []
    from_submit = []
    for path in sorted(set(posts)):
        if posts.count(path) > 1:
            from_submit.append(
                f"submitting the form once sends `POST {path}` {posts.count(path)} "
                f"times: one item is saved more than once, or the page reports an "
                f"error for a save that worked. Only one component should send it")
    if (payload.get("submitted") or {}).get("late"):
        from_submit.append(
            f"an item saved with the form (`POST {posts[0] if posts else ''}`) "
            f"does not appear until the page is reloaded: the list is not "
            f"loaded again after a save")
    never = (payload.get("submitted") or {}).get("never")
    if never:
        from_submit.append(
            f"an item saved with the form (`POST {posts[0] if posts else ''}`) "
            f"never appears on the page, although the page receives it from "
            f"`GET {never.get('from', '')}`: the list is not handed on in the form "
            f"the component that shows it reads")
    evidence["submit_checked"] = "submitted" in payload
    evidence["shown_checked"] = bool((payload.get("submitted") or {}).get("shown_checked"))
    evidence["never_shown"] = bool(never)
    findings += from_submit

    page = payload.get("page") or {}
    if not page:
        findings.append("the page never loaded")
        fatal = fatal or "the React app never loaded"
    elif int(page.get("text_length") or 0) == 0:
        findings.append("the page loads blank: it renders no text at all")
        fatal = fatal or "the React app renders nothing"

    detail = (f"built `{frontend}` and opened it in Chromium; "
              f"clicked {payload.get('clicked', 0)} button(s)")
    if payload.get("backend"):
        detail += f"; backend {payload['backend']} served /api"
    evidence["submit_only"] = bool(from_submit) and findings == from_submit
    if findings:
        outcome = VerificationOutcome.failed(CHECK, findings, shape=shape,
                                             detail=detail, evidence=evidence)
        if fatal:
            outcome.mark_fatal(fatal)
        return outcome
    return VerificationOutcome.verified(CHECK, shape=shape, detail=detail,
                                        evidence=evidence)
