"""Read-only local dashboard with live updates. Standard library only, bound to 127.0.0.1."""
from __future__ import annotations

import json
import os
import re
import socket
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import autopilot
import board
import factorylib as fl

WEB = Path(__file__).with_name("web")
STATIC = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/app.css": ("app.css", "text/css; charset=utf-8"),
    "/app.js": ("app.js", "text/javascript; charset=utf-8"),
    "/review.js": ("review.js", "text/javascript; charset=utf-8"),
    "/vendor/preact-htm.js": ("vendor/preact-htm.js", "text/javascript; charset=utf-8"),
    "/vendor/mermaid.min.js": ("vendor/mermaid.min.js", "text/javascript; charset=utf-8"),
    **{f"/fonts/plex-{w}.woff2": (f"vendor/plex-{w}.woff2", "font/woff2") for w in (400, 500, 600)},
}
CSP = "default-src 'self'; img-src 'self' data:; style-src 'self' 'unsafe-inline'; frame-ancestors 'none'"
REFRESH = 10.0          # recompute at least this often, for changes made outside the factory


def fingerprint(path: Path) -> tuple:
    seen = []
    for root, _, files in os.walk(path):
        for name in files:
            if name.endswith(".tmp"):
                continue
            try:
                st = os.stat(os.path.join(root, name))
            except OSError:
                continue
            seen.append((root, name, st.st_mtime_ns, st.st_size))
    return tuple(sorted(seen))


class Snapshots:
    """Caches per run so a busy factory does not make every other run re-read git."""

    def __init__(self, stores):
        self.stores = stores
        self.cache: dict = {}
        self.lock = threading.Lock()

    def cached(self, key, sig, build):
        hit = self.cache.get(key)
        if hit and hit[0] == sig and time.monotonic() - hit[1] < REFRESH:
            return hit[2]
        value = build()
        self.cache[key] = (sig, time.monotonic(), value)
        return value

    def take(self) -> dict:
        with self.lock:
            repos = []
            for store in self.stores:
                repo = {"name": store.main.name, "path": str(store.main), "runs": [], "epics": [], "errors": []}
                runs_sig = []
                for run in store.runs():
                    try:
                        sig = fingerprint(run.dir)
                        runs_sig.append(sig)
                        repo["runs"].append(self.cached((str(store.root), run.id), sig,
                                                        lambda r=run: board.describe(r)))
                    except Exception as e:      # one broken run must not blank the board
                        repo["errors"].append(f"{run.id}: {e}")
                for epic in fl.Epic.all(store):
                    try:
                        repo["epics"].append(self.cached((str(store.root), epic.id),
                                                         (fingerprint(epic.dir), tuple(runs_sig)), epic.summary))
                    except Exception as e:
                        repo["errors"].append(f"{epic.id}: {e}")
                try:
                    # Without `age`, which changes every second: the client works it out from last_tick.
                    pilot = autopilot.status(store)
                    repo["autopilot"] = {k: v for k, v in pilot.items() if k != "age"} if pilot else None
                except Exception as e:
                    repo["autopilot"] = None
                    repo["errors"].append(f"autopilot: {e}")
                conflicts = fl.read_json(store.root / "conflicts.json") or {}
                repo["conflicts"] = conflicts.get("pairs", []) if isinstance(conflicts, dict) else []
                # Not cached with the run: a newer prediction must not wait for the run's files to change.
                repo["runs"] = [{**r, "conflicts": fl.conflicts_for(conflicts, r["id"], r.get("head"))}
                                for r in repo["runs"]]
                repos.append(repo)
            return {"ts": fl.now(), "repos": repos}


class Hub:
    """One watcher thread, any number of browser tabs."""

    def __init__(self, snapshots, interval=0.7):
        self.snapshots, self.interval = snapshots, interval
        self.changed = threading.Condition()
        self.version, self.payload, self.body, self.clients = 0, "", "", 0

    def watch(self):
        while True:
            with self.changed:
                while not self.clients:
                    self.changed.wait()
            try:
                self.publish()
            except Exception as e:
                print(f"dashboard: {e}", file=sys.stderr)
            time.sleep(self.interval)

    def publish(self):
        snap = self.snapshots.take()
        body = json.dumps(snap["repos"], sort_keys=True)
        with self.changed:
            if body != self.body:
                self.body, self.payload = body, json.dumps(snap)
                self.version += 1
                self.changed.notify_all()

    def join(self, delta):
        with self.changed:
            self.clients += delta
            self.changed.notify_all()

    def wait(self, seen, timeout=15.0):
        with self.changed:
            self.changed.wait_for(lambda: self.version != seen, timeout)
            return self.version, (self.payload if self.version != seen else None)


def handler(stores, port, hub):
    allowed = {f"127.0.0.1:{port}", f"localhost:{port}"}

    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def head(self, code, ctype):
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Content-Security-Policy", CSP)

        def send(self, code, body, ctype="text/plain; charset=utf-8"):
            data = body.encode("utf-8") if isinstance(body, str) else body
            self.head(code, ctype)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def stream(self):
            self.head(200, "text/event-stream; charset=utf-8")
            self.end_headers()
            hub.join(1)
            try:
                seen = 0
                while True:
                    seen, payload = hub.wait(seen)
                    self.wfile.write(f"data: {payload}\n\n".encode() if payload else b": ping\n\n")
                    self.wfile.flush()
            except (BrokenPipeError, ConnectionError, OSError):
                pass
            finally:
                hub.join(-1)

        def do_GET(self):
            if self.headers.get("Host") not in allowed:      # blocks DNS rebinding
                return self.send(403, "forbidden")
            url = urlparse(self.path)
            q = {k: v[0] for k, v in parse_qs(url.query).items()}
            try:
                if url.path in STATIC:
                    name, ctype = STATIC[url.path]
                    return self.send(200, (WEB / name).read_bytes(), ctype)
                if url.path == "/api/stream":
                    return self.stream()
                if url.path == "/api/state":
                    return self.send(200, json.dumps(hub.snapshots.take()), "application/json")
                if url.path == "/api/review":
                    repo = int(q.get("repo", 0))
                    if not 0 <= repo < len(stores):
                        return self.send(400, "bad repo")
                    run = stores[repo].run(q.get("run", ""))
                    return self.send(200, json.dumps(board.review(run)), "application/json")
                if url.path == "/api/artifact":
                    name = q.get("name", "")
                    repo = int(q.get("repo", 0))
                    if not 0 <= repo < len(stores):
                        return self.send(400, "bad repo")
                    run = stores[repo].run(q.get("run", ""))
                    if name == "verify-log":
                        logs = sorted((run.art / "verify").glob("*.log"), key=lambda p: p.stat().st_mtime)
                        return self.send(200, logs[-1].read_text(encoding="utf-8") if logs else "(no checks yet)")
                    if not re.fullmatch(r"[a-zA-Z0-9-]+(\.v\d+)?\.(md|json)", name):
                        return self.send(400, "bad name")
                    return self.send(200, run.text(name) or "(empty)")
                return self.send(404, "not found")
            except Exception as e:
                return self.send(500, str(e))

    return H


def listening(port) -> bool:
    with socket.socket() as s:
        s.settimeout(0.3)
        return s.connect_ex(("127.0.0.1", port)) == 0


def serve(repos, port, detach) -> int:
    stores = [fl.Store(r) for r in repos]
    url = f"http://127.0.0.1:{port}/"
    if detach:
        if listening(port):
            print(f"something is already serving on {url} (use --port for another)")
            return 0
        argv = [sys.executable, str(Path(__file__).resolve().parent.parent / "bin" / "factory"),
                "dashboard", "--port", str(port)]
        for s in stores:
            argv += ["--repo", str(s.main)]
        flags = {"creationflags": 0x00000008 | 0x00000200} if os.name == "nt" else {"start_new_session": True}
        subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL, **flags)
        for _ in range(40):
            if listening(port):
                print(f"dashboard: {url}")
                return 0
            time.sleep(0.1)
        print("dashboard did not start; run without --detach to see why", file=sys.stderr)
        return 2
    hub = Hub(Snapshots(stores))
    threading.Thread(target=hub.watch, daemon=True).start()
    server = ThreadingHTTPServer(("127.0.0.1", port), handler(stores, port, hub))
    server.daemon_threads = True
    announce(stores, port)
    print(f"dashboard: {url}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        retire(stores)
    return 0


def announce(stores, port):
    """Tell `factory next` where the board is, so a human gate can link to its plan review page."""
    rec = {"pid": os.getpid(), "port": port, "repos": [str(s.main) for s in stores], "started": fl.now()}
    for s in stores:
        try:
            fl.write_json(s.root / "dashboard.json", rec)
        except OSError:
            pass


def retire(stores):
    for s in stores:
        try:
            if (fl.read_json(s.root / "dashboard.json") or {}).get("pid") == os.getpid():
                (s.root / "dashboard.json").unlink()
        except (OSError, ValueError):
            pass
