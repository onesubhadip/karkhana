"""Simulated factories, so you can watch the board move without spending any tokens.

    python3 tests/demo.py                      live board on http://127.0.0.1:8790/, the story on a loop
    python3 tests/demo.py --record board.html  the same story as one self-contained page

Everything goes through the real CLI and hooks in a throwaway repository. Only the agents are faked.
"""
import argparse
import base64
import json
import re
import signal
import subprocess
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import test_factory as t

sys.path.insert(0, str(t.ROOT / "lib"))
import dashboard   # noqa: E402
import factorylib as fl   # noqa: E402

STAMP = re.compile(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ")
SPEC = """# {title}

## Goal
Quotes respect a per-counterparty limit, and every rejection is visible downstream.

## Non-goals
- No change to how limits are edited; `limits.yml` stays the source.

## Design
- `NettingEngine` gets a per-counterparty limit, read from `limits.yml`
- Rejected quotes are published to `rfq.rejected` with a reason

## Tasks
1. Load limits at start-up (`LimitsLoader`), with a test for a missing file.
2. Check the limit in `QuotePolicy#accept`, test-first.
3. Publish rejections to `rfq.rejected`.

## Test plan
`QuotePolicyTest` covers each acceptance criterion; the existing `RfqFlowIT` must keep passing.

## Performance
The hot path must stay **allocation free**. No locks on the quoting thread.
"""
# Made-up token figures (input, output, cache read, cache write) for the fake agents.
TOKENS = {"analyst": (2100, 6400, 182000, 38000), "planner": (1500, 11800, 240000, 26000),
          "plan-reviewer": (900, 3100, 96000, 14000), "builder": (4200, 31500, 1260000, 88000),
          "code-reviewer": (1300, 5200, 210000, 21000), "security-reviewer": (1100, 4300, 175000, 19000),
          "jvm-reviewer": (800, 3900, 120000, 16000)}
# The model each fake agent "runs on", as its transcript would say.
MODELS = {"analyst": "claude-sonnet-5-5"}
DIAGRAM = """
## Diagrams
```mermaid
sequenceDiagram
  participant T as Trader screen
  participant S as SearchService
  participant K as Kafka topics
  T->>S: search(tradeId)
  S->>K: scan trades, fills, allocations
  K-->>S: matching records
  S-->>T: one timeline per trade
```
"""
TRACKER = "#!/bin/sh\nn=$(cat .jira-n 2>/dev/null || echo 140); n=$((n+1)); echo $n > .jira-n\necho PRICE-$n https://jira.example.com/browse/PRICE-$n\n"


class Story(t.Base):
    def runTest(self):
        pass

    def setUp(self):
        super().setUp()
        gradle = self.repo / "gradlew"
        gradle.write_text("#!/bin/sh\nsleep ${DEMO_BUILD_SECONDS:-3}\ntest ! -f src/broken\n")
        gradle.chmod(0o755)
        t.sh(["git", "add", "-A"], self.repo)
        t.sh(["git", "commit", "-qm", "build script"], self.repo)
        origin = self.repo.parent / "origin.git"
        t.sh(["git", "init", "-q", "--bare", "-b", "main", str(origin)], self.repo)
        t.sh(["git", "remote", "add", "origin", str(origin)], self.repo)
        t.sh(["git", "push", "-q", "-u", "origin", "main"], self.repo)
        tracker = self.repo.parent / "jira.sh"
        tracker.write_text(TRACKER)
        tracker.chmod(0o755)
        self.configure(verify=["./gradlew test"], pr={"provider": "manual"},
                       epic={"max_active": 3, "exclusive_paths": ["VERSION", "*/db/migration/"], "hold_on_overlap": False},
                       autopilot={"interval_seconds": 10, "stale_seconds": 180, "agent_timeout_seconds": 1800},
                       tracker={"provider": "command", "command": {"create": [str(tracker), "{title}"]}})
        self.wts, self.held = {}, {}

    # what Claude Code's hooks would report
    def hook(self, run, event, agent, **kw):
        ev = {"cwd": str(self.wts[run]), "hook_event_name": event, "agent_type": f"factory:{agent}",
              "agent_id": f"{run}-{agent}", **kw}
        t.sh([*t.HOOK, "track"], self.wts[run], json.dumps(ev))

    def session(self, run):
        return Path(self.tmp.name) / "sessions" / f"{run}.jsonl"

    def start(self, run, agent):
        """The agent starts (declared model from its frontmatter), and its transcript gets a first
        reply, so its next tool call records the model it actually runs on."""
        self.hook(run, "SubagentStart", agent)
        sub = self.session(run).with_suffix("") / "subagents" / f"agent-{run}-{agent}.jsonl"
        sub.parent.mkdir(parents=True, exist_ok=True)
        self.session(run).write_text("")
        sub.write_text(self.line(f"msg_{run}_{agent}_0", agent, 0, 0) + "\n")

    @staticmethod
    def line(mid, agent, *tokens, text="ok"):
        rec = json.loads(t.assistant(mid, *tokens, text=text))
        rec["message"]["model"] = MODELS.get(agent, "claude-opus-5-5")
        return json.dumps(rec)

    def stop(self, run, agent, tokens=None):
        """With tokens, the agent leaves a transcript as Claude Code writes it: one line per content
        block, so its first message appears twice and must be counted once."""
        kw = {}
        if tokens:
            half = [n // 2 for n in tokens]
            rest = [n - h for n, h in zip(tokens, half)]
            first = self.line(f"msg_{run}_{agent}_1", agent, *half, text="Reading the code")
            path = Path(self.tmp.name) / "transcripts" / f"{run}-{agent}-{time.monotonic_ns()}.jsonl"
            path.parent.mkdir(exist_ok=True)
            path.write_text("\n".join([first, first, self.line(f"msg_{run}_{agent}_2", agent, *rest)]) + "\n")
            kw["agent_transcript_path"] = str(path)
        self.hook(run, "SubagentStop", agent, **kw)

    def worked(self, run, agent, *steps):
        """An agent that starts, does its steps and finishes, leaving its token figures."""
        self.start(run, agent)
        for step in steps:
            step()
        self.stop(run, agent, TOKENS[agent])

    def tool(self, run, agent, tool, **inp):
        self.hook(run, "PostToolUse", agent, tool_name=tool, tool_input=inp, transcript_path=str(self.session(run)))

    def feature(self, title):
        run, wt = self.new(title)
        self.wts[run] = wt
        return run

    def write_spec(self, run, title):
        self.spec(run, self.wts[run], SPEC.format(title=title))

    def ready_for_approval(self, run, title, spent=False):
        if not spent:
            self.discover(run)
            self.write_spec(run, title)
            self.plan_review(run)
            return
        self.worked(run, "analyst", lambda: self.discover(run))
        self.worked(run, "planner", lambda: self.write_spec(run, title))
        self.worked(run, "plan-reviewer", lambda: self.plan_review(run))

    def approve_plan(self, run):
        self.human(self.nxt(run)["approval_command"])
        self.f("ticket", run)

    def build(self, run, name, body):
        self.commit(self.wts[run], f"src/{name}.java", body)
        self.report(run, self.wts[run])

    def verdict(self, run, who, verdict=t.OK):
        self.stop(run, f"{who}-reviewer", TOKENS[f"{who}-reviewer"])
        self.f("review", run, who, self.store().run(run).head()[:12], stdin=json.dumps(t.verdict_for(who, verdict)))

    def store(self):
        return fl.Store(str(self.repo))

    def backdate(self, run, minutes):
        shift = timedelta(minutes=minutes)

        def older(m):
            d = datetime.strptime(m.group(), "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc) - shift
            return d.strftime("%Y-%m-%dT%H:%M:%SZ")

        for p in self.store().run(run).dir.rglob("*.json*"):
            p.write_text(STAMP.sub(older, p.read_text()))

    def seed(self):
        r = self.r = {}
        r["merged"] = self.feature("Stop duplicate fills after a venue reconnect")
        self.ready_for_approval(r["merged"], "Duplicate fills", spent=True)
        self.approve_plan(r["merged"])
        self.worked(r["merged"], "builder", lambda: self.build(r["merged"], "Dedup", "class Dedup {}\n"))
        self.f("verify", r["merged"])
        for who in ("code", "security"):
            self.worked(r["merged"], f"{who}-reviewer")
        self.review_all(r["merged"])
        self.f("pr", r["merged"])
        self.human(self.nxt(r["merged"])["approval_command"])
        self.backdate(r["merged"], 190)

        r["throttle"] = self.feature("Throttle RFQ auto-quoting per counterparty")
        self.ready_for_approval(r["throttle"], "RFQ throttling", spent=True)
        self.approve_plan(r["throttle"])
        self.worked(r["throttle"], "builder",
                    lambda: self.build(r["throttle"], "Throttle", "class Throttle { synchronized void onQuote() {} }\n"))
        self.f("verify", r["throttle"])
        self.backdate(r["throttle"], 14)
        for who in ("code", "security", "jvm"):
            self.start(r["throttle"], f"{who}-reviewer")

        r["search"] = self.feature("Search every Kafka topic by trade ID")
        self.worked(r["search"], "analyst", lambda: self.discover(r["search"]))
        self.worked(r["search"], "planner", lambda: self.write_spec(r["search"], "Entity search"))
        self.worked(r["search"], "plan-reviewer", lambda: self.plan_review(r["search"], {
            "verdict": "changes_requested", "summary": "The design never says which topics are scanned.",
            "findings": [{"severity": "major", "title": "Topics to scan are unspecified", "file": "spec.md",
                          "detail": "A trade split across fills and allocations is missed when only `trades` is read."}]}))
        v2 = SPEC.format(title="Entity search").replace(
            "## Tasks", "- Scan `trades`, `fills` and `allocations`, merged into one timeline per trade\n" + DIAGRAM + "\n## Tasks")
        self.worked(r["search"], "planner", lambda: self.spec(r["search"], self.wts[r["search"]], v2))
        self.worked(r["search"], "plan-reviewer", lambda: self.plan_review(r["search"]))
        self.backdate(r["search"], 26)

        r["accrued"] = self.feature("Show accrued interest on the blotter")
        self.discover(r["accrued"], [
            {"question": "Which day-count convention applies?", "why": "Changes the accrual formula for every bond",
             "options": ["From instrument reference data", "ACT/360 for all"], "recommended": "From instrument reference data"},
            {"question": "Should matured positions show zero or be hidden?", "options": ["Show zero", "Hide them"],
             "recommended": "Show zero"}])
        self.backdate(r["accrued"], 41)

        r["cache"] = self.feature("Cache day-count conventions in pricing")
        self.ready_for_approval(r["cache"], "Day-count cache", spent=True)
        self.approve_plan(r["cache"])
        self.backdate(r["cache"], 9)
        self.start(r["cache"], "builder")
        self.tool(r["cache"], "builder", "Edit", file_path="src/DayCountCache.java")

        r["curves"] = self.feature("Stream curve updates to the trader screen")
        self.discover(r["curves"])
        self.backdate(r["curves"], 4)
        self.start(r["curves"], "planner")
        self.tool(r["curves"], "planner", "Read", file_path="src/CurvePublisher.java")

        items = [
            {"key": "contracts", "title": "Define netting messages", "touches": ["api/"], "depends_on": []},
            {"key": "flag", "title": "Feature flag for netting by desk", "touches": ["config/", "VERSION"], "depends_on": []},
            {"key": "limits", "title": "Netting limits per desk", "touches": ["config/netting.yml"], "depends_on": [],
             "lane": "quick"},
            {"key": "engine", "title": "Net settlements in the new engine", "touches": ["engine/"], "depends_on": ["contracts"]},
            {"key": "report", "title": "Reconciliation report for netted trades", "touches": ["report/"], "depends_on": ["engine"]},
            {"key": "release", "title": "Release notes and version bump", "touches": ["VERSION", "docs/"], "depends_on": []},
        ]
        for i in items:
            i.update(description=f"{i['title']}.", acceptance_criteria=["Behaviour is covered by tests"])
        e = json.loads(self.f("epic", "new", "--title", "Move settlement netting to the new engine",
                              stdin="netting").stdout)["epic"]
        self.f("epic", "plan", e, stdin=json.dumps({"contracts": "Messages are additive only.", "items": items}))
        self.human(json.loads(self.f("epic", "show", e).stdout)["approval_command"])
        self.f("epic", "dispatch", e)
        for run in self.store().runs():
            if run.meta.get("item") in ("contracts", "flag", "limits"):
                r[run.meta["item"]], self.wts[run.id] = run.id, run.wt
        self.discover(r["contracts"])
        self.start(r["contracts"], "planner")
        # Two items change config/ at once (optimistic), and their edits to one file would conflict.
        self.discover(r["flag"])
        self.write_spec(r["flag"], "Netting flag")
        self.plan_review(r["flag"])
        self.approve_plan(r["flag"])
        self.build(r["flag"], "NettingFlag", "class NettingFlag {}\n")
        self.commit(self.wts[r["flag"]], "config/netting.yml", "netting:\n  enabled_desks: [rates]\n")
        self.commit(self.wts[r["limits"]], "config/netting.yml", "netting:\n  limit_per_desk: 250000000\n")
        self.f("conflicts")
        self.f("epic", "autopilot", e, "on")
        self.epic = e

        other = [{"key": k, "title": title, "touches": [p], "depends_on": [], "description": f"{title}.",
                  "acceptance_criteria": ["Behaviour is covered by tests"]}
                 for k, title, p in (("surface", "Subscribe to vol surface updates", "marketdata/"),
                                     ("reprice", "Reprice open option quotes", "pricing/options/"))]
        e2 = json.loads(self.f("epic", "new", "--title", "Reprice options on vol surface changes",
                               stdin="vol").stdout)["epic"]
        self.f("epic", "plan", e2, stdin=json.dumps({"contracts": "Surface events are versioned.", "items": other}))

    def scenes(self):
        """Each step is one thing happening in one factory."""
        r = self.r
        yield lambda: self.tool(r["cache"], "builder", "Bash", command="./gradlew test", description="Running the pricing tests")
        yield lambda: self.verdict(r["throttle"], "code")
        yield lambda: (self.verdict(r["throttle"], "security"), self.tool(r["throttle"], "jvm-reviewer", "Read", file_path="src/Throttle.java"))
        yield lambda: self.verdict(r["throttle"], "jvm")
        yield lambda: self.f("pr", r["throttle"])
        yield lambda: (self.stop(r["cache"], "builder", TOKENS["builder"]), self.build(r["cache"], "DayCountCache", "class DayCountCache {}\n"))
        yield "verify"
        yield lambda: [self.start(r["cache"], f"{w}-reviewer") for w in ("code", "security")]
        yield lambda: (self.f("submit", r["accrued"], "answers", stdin="From reference data. Show zero."),
                       self.start(r["accrued"], "planner"))
        yield lambda: (self.stop(r["curves"], "planner"), self.write_spec(r["curves"], "Curve streaming"),
                       self.start(r["curves"], "plan-reviewer"))
        yield lambda: (self.verdict(r["cache"], "code"), self.verdict(r["cache"], "security", {
            "verdict": "changes_requested", "summary": "Cache key can be forged across desks.",
            "findings": [{"severity": "major", "title": "Cache key omits the desk", "file": "src/DayCountCache.java",
                          "line": 42, "detail": "Desk A warms the cache for EUR; desk B then reads desk A's convention.",
                          "fix": "Key the cache by (desk, currency)."}]}))
        yield lambda: (self.start(r["cache"], "builder"), self.tool(r["cache"], "builder", "Edit", file_path="src/DayCountCache.java"))
        yield lambda: self.human(self.nxt(r["throttle"])["approval_command"])
        yield lambda: (self.stop(r["curves"], "plan-reviewer"), self.plan_review(r["curves"]))
        yield lambda: self.human(f"/factory:feedback {r['curves']} plan Also show each curve's as-of time on the screen")
        yield lambda: self.start(r["curves"], "planner")
        yield self.upstream_change
        yield lambda: self.f("refresh", r["cache"], ok=False)
        yield lambda: (self.start(r["cache"], "builder"),
                       self.tool(r["cache"], "builder", "Edit", file_path="src/DayCountCache.java"))
        yield self.resolve_conflict
        yield lambda: (self.approve_plan(r["search"]), self.start(r["search"], "builder"),
                       self.tool(r["search"], "builder", "Write", file_path="src/EntitySearch.java"))

    # The crew: what the sessions the autopilot launches would do, so the epic keeps moving --------
    def crew(self):
        """One step for every run of the netting epic: start the agent its stage needs, or finish
        the one that is running; run the command it waits on; and, after a short hold, play the
        person at its gates. Returns whether anything happened."""
        moved = False
        for run in self.store().runs():
            if run.meta.get("epic") == self.epic and not run.meta.get("cancelled"):
                try:
                    moved |= self.crew_step(run)
                except AssertionError as e:      # a step the CLI refused: say so, keep the board going
                    print(f"crew: {run.id}: {str(e).splitlines()[0][:200]}", flush=True)
        return moved

    def crew_step(self, run):
        rid, key = run.id, run.meta.get("item") or "item"
        self.wts[rid] = run.wt
        n = self.nxt(rid)
        stage, action = n["stage"], n["action"]
        if action == "stop":
            return False
        if n.get("needs_human"):
            if stage not in ("awaiting_plan_approval", "awaiting_merge", "awaiting_input"):
                return False
            self.held[rid] = self.held.get(rid, 0) + 1
            if self.held[rid] < 3:               # the person takes a moment to look
                return True
            del self.held[rid]
            if stage == "awaiting_input":
                self.f("submit", rid, "answers", stdin="Take the recommended options.")
            else:
                self.human(n["approval_command"])
            return True
        if action == "command":
            self.f(*n["command"].split()[1:], ok=False)
            return True
        roles = [a.split(":", 1)[1] for a in ([n["agent"]] if action == "agent" else n["agents"])]
        running = set(fl.read_json(run.dir / "active.json", {}).values())
        todo = [r for r in roles if r not in running]
        for role in todo:
            self.start(rid, role)
            self.tool(rid, role, "Read", file_path=f"src/{key.title()}.java")
        if todo:
            return True
        for role in roles:
            if role.endswith("-reviewer") and role != "plan-reviewer":
                self.verdict(rid, role.removesuffix("-reviewer"))
                continue
            if role == "analyst":
                self.discover(rid)
            elif role == "planner":
                self.write_spec(rid, run.meta["title"])
            elif role == "plan-reviewer":
                self.plan_review(rid)
            elif role == "builder":
                self.build(rid, key.title(), f"class {key.title()} {{ /* {fl.now()} */ }}\n")
            self.stop(rid, role, TOKENS.get(role))
        return True

    def upstream_change(self):
        """Someone else's change to the same file lands on origin/main."""
        p = self.repo / "src" / "DayCountCache.java"
        p.write_text("class DayCountCache { /* from main: ACT/365F default */ }\n")
        t.sh(["git", "add", "src/DayCountCache.java"], self.repo)
        t.sh(["git", "commit", "-qm", "Default day count"], self.repo)
        t.sh(["git", "push", "-q", "origin", "main"], self.repo)

    def resolve_conflict(self):
        wt = self.wts[self.r["cache"]]
        (wt / "src" / "DayCountCache.java").write_text("class DayCountCache { /* keyed by desk; ACT/365F default */ }\n")
        t.sh(["git", "add", "src/DayCountCache.java"], wt)
        t.sh(["git", "commit", "-q", "--no-edit"], wt)

    def verify_live(self, during=None):
        th = threading.Thread(target=self.f, args=("verify", self.r["cache"]))
        th.start()
        marker = self.store().run(self.r["cache"]).dir / "verifying.json"
        for _ in range(100):
            if marker.exists():
                break
            time.sleep(0.05)
        if during:
            during()
        th.join()


def fake_claude(story) -> dict:
    """An environment whose `claude` only notes the launch: the autopilot really runs, the sessions are fake."""
    bin_ = Path(story.tmp.name) / "bin"
    bin_.mkdir(exist_ok=True)
    (bin_ / "claude").write_text("#!/bin/sh\necho \"$@\" >> \"$(dirname \"$0\")/launches.log\"\n")
    (bin_ / "claude").chmod(0o755)
    import os
    return {**os.environ, "PATH": f"{bin_}{os.pathsep}{os.environ['PATH']}"}


def record(story, out):
    snapshots = dashboard.Snapshots([story.store()])
    frames, artifacts = [], {}
    real = str(story.repo.parent)

    def frame(hold=2800):
        snapshots.cache.clear()
        snap = snapshots.take()
        snap["repos"][0]["name"] = "pricing-platform"
        frames.append({"snap": json.loads(json.dumps(snap).replace(real + "/repo", "~/code/pricing-platform")),
                       "hold": hold})
        for run in story.store().runs():
            for p in run.art.glob("*.[mj]*"):
                artifacts[f"{run.id}/{p.name}"] = p.read_text().replace(real + "/repo", "~/code/pricing-platform")

    story.seed()
    subprocess.run([*t.CLI, "autopilot", "--once"], cwd=story.repo, env=fake_claude(story), capture_output=True)
    frame(4500)
    for scene in story.scenes():
        if scene == "verify":
            frame()
            story.verify_live(during=frame)
        else:
            scene()
        frame()
    frames[-1]["hold"] = 8000

    web = dashboard.WEB
    css = (web / "app.css").read_text()
    for w in (400, 500, 600):
        font = base64.b64encode((web / "vendor" / f"plex-{w}.woff2").read_bytes()).decode()
        css = css.replace(f"/fonts/plex-{w}.woff2", f"data:font/woff2;base64,{font}")
    data = json.dumps({"frames": frames, "artifacts": artifacts}).replace("</", "<\\/")
    scripts = [(web / "vendor" / "preact-htm.js").read_text(), f"window.FACTORY_REPLAY={data};",
               (web / "review.js").read_text(), (web / "app.js").read_text()]
    page = ('<!doctype html><html lang="en"><head><meta charset="utf-8">'
            '<meta name="viewport" content="width=device-width, initial-scale=1"><title>Factory board</title>'
            f'<style>{css}</style></head><body><div id="app"></div>'
            + "".join(f"<script>{s}</script>" for s in scripts) + "</body></html>")
    with open(out, "w", encoding="utf-8") as f:
        f.write(page)
    print(f"recorded {len(frames)} frames to {out} ({len(page) // 1024} KB)")


def serve(story, port):
    """The board and a real autopilot over the story's repository; the board must come up."""
    server = subprocess.Popen([*t.CLI, "dashboard", "--port", str(port)], cwd=story.repo)
    pilot = subprocess.Popen([*t.CLI, "autopilot"], cwd=story.repo, env=fake_claude(story),
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    for _ in range(100):
        if server.poll() is not None:
            pilot.terminate()
            raise SystemExit(f"the board did not start on port {port}; is another one running there?")
        if (fl.read_json(story.store().root / "dashboard.json") or {}).get("pid") == server.pid:
            return server, pilot
        time.sleep(0.1)
    server.kill()
    pilot.terminate()
    raise SystemExit(f"the board did not start on port {port}")


def play(story, pace, rest):
    """The scripted scenes, with the crew moving the epic on between them. After the last scene the
    crew carries on until the epic has nothing left to do (or `rest` seconds pass)."""
    for scene in story.scenes():
        story.verify_live() if scene == "verify" else scene()
        story.crew()
        time.sleep(pace)
    quiet, until = 0, time.monotonic() + rest
    while quiet < 3 and time.monotonic() < until:
        quiet = 0 if story.crew() else quiet + 1
        time.sleep(pace)


def live(port, pace, loop, rest):
    # Ending the demo with `kill` stops the board and the autopilot too, not just this process.
    def interrupt(*_):
        raise KeyboardInterrupt
    signal.signal(signal.SIGTERM, interrupt)
    story = Story()
    story.setUp()
    story.seed()
    server, pilot = serve(story, port)
    rounds = 1
    try:
        while True:
            time.sleep(pace)
            play(story, pace, rest)
            if not loop:
                print("story finished; the board stays up until Ctrl+C", flush=True)
                server.wait()
                return
            # Set the next round up while this board stays on screen, then swap boards on the port:
            # the page reconnects on its own and shows the new round.
            nxt = Story()
            nxt.setUp()
            nxt.seed()
            pilot.terminate()
            server.terminate()
            server.wait()
            story.tearDown()
            story, rounds = nxt, rounds + 1
            server, pilot = serve(story, port)
            print(f"round {rounds} started", flush=True)
    except KeyboardInterrupt:
        pass
    finally:
        pilot.terminate()
        server.kill()
        story.tearDown()


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--record", metavar="FILE")
    ap.add_argument("--port", type=int, default=8790)
    ap.add_argument("--pace", type=float, default=4.0, help="seconds between steps")
    ap.add_argument("--once", action="store_true", help="play the story once instead of starting over")
    ap.add_argument("--rest", type=float, default=300, help="how long the crew may carry on after the last scene")
    a = ap.parse_args()
    if a.record:
        story = Story()
        story.setUp()
        try:
            record(story, a.record)
        finally:
            story.tearDown()
    else:
        live(a.port, a.pace, not a.once, a.rest)
