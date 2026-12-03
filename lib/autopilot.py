"""Autopilot: keeps an approved epic moving without a human watching.

One long-running process per repository. Each tick it picks up merges, starts the ready items of
epics that have the autopilot on, resumes runs that can continue but have no live session, and
predicts conflicts between active branches. It never approves, merges or answers a question: it
only starts and resumes sessions, and the gates stay where `factory next` puts them.
"""
from __future__ import annotations

import contextlib
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import factorylib as fl

RECORD = "autopilot.json"


def record_path(store: fl.Store) -> Path:
    return store.root / RECORD


def status(store: fl.Store) -> dict | None:
    """The autopilot record with `alive` (its process is running) and `age` (seconds since its last
    tick), or None if the autopilot never ran in this repository."""
    rec = fl.read_json(record_path(store))
    if not isinstance(rec, dict):
        return None
    pid = rec.get("pid")
    alive = isinstance(pid, int) and not rec.get("stopped") and fl.pid_alive(pid)
    last = rec.get("last_tick")
    age = None
    if isinstance(last, str):
        with contextlib.suppress(ValueError):
            age = max(0, int(time.time() - fl.datetime.strptime(last, fl.TIME_FORMAT)
                             .replace(tzinfo=fl.timezone.utc).timestamp()))
    return {**rec, "alive": alive, "age": age}


def age_of(ts: str | None) -> float:
    if not ts:
        return float("inf")
    try:
        then = fl.datetime.strptime(ts, fl.TIME_FORMAT).replace(tzinfo=fl.timezone.utc).timestamp()
    except ValueError:
        return float("inf")
    return time.time() - then


def launch(run: fl.Run) -> tuple[bool, str]:
    """Start a background Claude Code session on the run (`claude --bg`)."""
    try:
        p = subprocess.run(fl.launch_command(run), cwd=run.wt, capture_output=True, text=True, timeout=60)
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError) as e:
        return False, str(e)
    if p.returncode != 0:
        return False, (p.stderr or p.stdout).strip()[:300] or f"exit {p.returncode}"
    return True, p.stdout.strip()[:300]


class Autopilot:
    def __init__(self, store: fl.Store, epic: str | None = None, interval: int | None = None):
        self.store, self.epic = store, epic
        cfg = store.config()["autopilot"]
        self.interval = interval or cfg["interval_seconds"]
        self.stale, self.agent_timeout = cfg["stale_seconds"], cfg["agent_timeout_seconds"]
        self.started = fl.now()
        self.actions: list[str] = []
        self.stop = False
        if epic is not None:
            fl.Epic(store, epic)             # raises for an unknown epic

    # ownership ------------------------------------------------------------------
    def claim(self):
        """One autopilot per repository: refuse while another one's process is alive."""
        with self.store.lock("autopilot-start"):
            cur = status(self.store)
            if cur and cur["alive"] and cur.get("pid") != os.getpid():
                raise fl.FactoryError(f"the autopilot is already running in this repository (pid {cur['pid']}); "
                                      "stop it with `factory autopilot --stop`")
            self.write(last_action="started", errors=[])

    def write(self, **kw):
        rec = fl.read_json(record_path(self.store)) or {}
        if rec.get("pid") != os.getpid():
            rec = {}
        rec.update({"pid": os.getpid(), "started": self.started, "interval": self.interval, "epic": self.epic,
                    "stopped": None, "actions": self.actions[-20:], **kw})
        fl.write_json(record_path(self.store), rec)

    # one tick -----------------------------------------------------------------
    def enabled_epics(self) -> list[fl.Epic]:
        out = []
        for e in fl.Epic.all(self.store):
            if self.epic and e.id != self.epic:
                continue
            if e.meta.get("autopilot") and e.approved():
                out.append(e)
        return out

    def live(self, run: fl.Run) -> bool:
        """Whether a session is still working on the run: a recent tool call or launch, a verify
        whose process is alive, or an agent still running (up to agent_timeout_seconds)."""
        beat = (fl.read_json(run.dir / "heartbeat.json") or {}).get("ts")
        if age_of(beat) < self.stale:
            return True
        launched = [e["ts"] for e in run.events(limit=50) if e["kind"] in ("launched", "relaunched")]
        if launched and age_of(launched[-1]) < self.stale:
            return True
        verifying = fl.read_json(run.dir / "verifying.json") or {}
        if isinstance(verifying.get("pid"), int) and fl.pid_alive(verifying["pid"]):
            return True
        active = fl.read_json(run.dir / "active.json", {})
        return bool(active) and age_of(beat) < self.agent_timeout

    def tick(self) -> dict:
        done, errors = [], []

        def act(text):
            done.append(text)
            self.actions.append(f"{fl.now()} {text}")

        # 1. merges on the host, and the newest base for refresh decisions
        bases = {r.meta["base"] for r in self.store.runs() if not r.meta.get("cancelled")}
        if fl.git(["remote"], self.store.main, check=False):
            for base in sorted(bases):
                fl.git(["fetch", "--quiet", "origin", base], self.store.main, check=False)
        for r in self.store.runs():
            pr = r.data("pr.json") or {}
            if not pr or pr.get("merged") or r.meta.get("cancelled"):
                continue
            try:
                if r.sync():
                    act(f"{r.id}: merged on the host")
            except (fl.FactoryError, OSError) as e:
                errors.append(f"{r.id}: {e}")

        epics = self.enabled_epics()
        # 2. start ready items, up to epic.max_active
        for e in epics:
            try:
                created = e.dispatch()
            except (fl.FactoryError, OSError) as err:
                errors.append(f"{e.id}: {err}")
                continue
            for run in created:
                ok, why = launch(run)
                run.event("launched", "autopilot" if ok else f"autopilot could not launch: {why}")
                act(f"{e.id}: started {run.meta['item']} as {run.id}" + ("" if ok else f" (launch failed: {why})"))
                if not ok:
                    errors.append(f"{run.id}: could not launch: {why}")

        # 3. resume runs that can continue but have no live session
        ids = {e.id for e in epics}
        for r in self.store.runs():
            if r.meta.get("epic") not in ids or r.meta.get("cancelled"):
                continue
            try:
                n = r.next()
                if n.get("needs_human") or n["action"] == "stop" or self.live(r):
                    continue
                ok, why = launch(r)
                r.event("relaunched", f"autopilot, at {n['stage']}" + ("" if ok else f"; launch failed: {why}"))
                act(f"{r.id}: resumed at {n['stage']}" + ("" if ok else f" (launch failed: {why})"))
                if not ok:
                    errors.append(f"{r.id}: could not launch: {why}")
            except (fl.FactoryError, OSError) as err:
                errors.append(f"{r.id}: {err}")

        # 4. conflicts between active branches, for the board
        try:
            fl.predict_conflicts(self.store)
        except (fl.FactoryError, OSError) as err:
            errors.append(f"conflicts: {err}")

        self.write(last_tick=fl.now(), last_action=done[-1] if done else (self.last_action() or None),
                   errors=errors[-10:])
        return {"actions": done, "errors": errors}

    def last_action(self):
        return (fl.read_json(record_path(self.store)) or {}).get("last_action")

    def forever(self):
        def quit_(*_):
            self.stop = True
        signal.signal(signal.SIGTERM, quit_)
        signal.signal(signal.SIGINT, quit_)
        self.claim()
        try:
            while not self.stop:
                try:
                    self.tick()
                except Exception as e:      # one bad tick must not end the autopilot
                    self.write(last_tick=fl.now(), errors=[f"tick failed: {e}"])
                deadline = time.monotonic() + self.interval
                while not self.stop and time.monotonic() < deadline:
                    time.sleep(min(1.0, self.interval))
        finally:
            self.write(stopped=fl.now(), last_action="stopped")


def detach(store: fl.Store, epic: str | None, interval: int | None) -> int:
    cur = status(store)
    if cur and cur["alive"]:
        print(f"the autopilot is already running (pid {cur['pid']}, last tick {cur.get('last_tick') or 'pending'})")
        return 0
    argv = [sys.executable, str(Path(__file__).resolve().parent.parent / "bin" / "factory"), "autopilot"]
    if epic:
        argv += ["--epic", epic]
    if interval:
        argv += ["--interval", str(interval)]
    store.root.mkdir(parents=True, exist_ok=True)
    log = (store.root / "autopilot.log").open("ab")
    flags = {"creationflags": 0x00000008 | 0x00000200} if os.name == "nt" else {"start_new_session": True}
    p = subprocess.Popen(argv, cwd=store.main, stdin=subprocess.DEVNULL, stdout=log, stderr=log, **flags)
    for _ in range(50):
        cur = status(store)
        if cur and cur.get("pid") == p.pid:
            print(f"autopilot running (pid {p.pid}); the board shows its last tick")
            return 0
        if p.poll() is not None:
            break
        time.sleep(0.1)
    print(f"the autopilot did not start; see {store.root / 'autopilot.log'}", file=sys.stderr)
    return 2


def stop(store: fl.Store) -> int:
    cur = status(store)
    if not cur or not cur["alive"]:
        print("the autopilot is not running")
        return 0
    with contextlib.suppress(ProcessLookupError):
        os.kill(cur["pid"], signal.SIGTERM)
    for _ in range(50):
        if not fl.pid_alive(cur["pid"]) or (status(store) or {}).get("stopped"):
            break
        time.sleep(0.1)
    print(f"stopped the autopilot (pid {cur['pid']})")
    return 0
