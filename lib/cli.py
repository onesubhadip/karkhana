"""Command line interface. Agents talk to the factory only through these commands."""
from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
from pathlib import Path

import factorylib as fl

SHOW = ("intake", "discovery", "questions", "answers", "spec", "plan", "build-report", "plan-reviews",
        "reviews", "verify-log", "pr-body", "feedback", "ticket")


def read_input(path):
    if path in (None, "-"):
        return sys.stdin.read()
    return Path(path).read_text(encoding="utf-8")


def detect_verify(root: Path) -> list[str]:
    if (root / "gradlew").exists():
        return ["./gradlew --no-daemon check"]
    if (root / "mvnw").exists():
        return ["./mvnw -B -q verify"]
    if (root / "pom.xml").exists():
        return ["mvn -B -q verify"]
    if (root / "build.gradle").exists() or (root / "build.gradle.kts").exists():
        return ["gradle check"]
    if (root / "package.json").exists():
        return ["npm test"]
    if (root / "pyproject.toml").exists() or (root / "pytest.ini").exists():
        return ["python3 -m pytest -q"]
    if (root / "go.mod").exists():
        return ["go vet ./...", "go test ./..."]
    if (root / "Cargo.toml").exists():
        return ["cargo test"]
    return []


def parser():
    p = argparse.ArgumentParser(prog="factory", description="Software factory state and gates")
    s = p.add_subparsers(dest="cmd", required=True)
    s.add_parser("init", help="write .claude/factory.json")
    d = s.add_parser("doctor", help="check that this repository is ready for factory runs")
    d.add_argument("--offline", action="store_true", help="skip calls to GitHub and the tracker")
    n = s.add_parser("new", help="create a run: branch, worktree, intake")
    n.add_argument("--title", required=True)
    n.add_argument("--intake", default="-", help="file with the request, or - for stdin")
    n.add_argument("--base")
    n.add_argument("--ticket", help="link an existing ticket, e.g. PRICE-123, instead of creating one")
    n.add_argument("--launch", action="store_true", help="also start a background Claude session")
    n.add_argument("--quick", action="store_true",
                   help="quick lane: a small change whose intake has a description and an '## Acceptance "
                        "criteria' list; no spec or plan gates, and the run moves to the full lane if its diff "
                        "breaks a routing.quick_lane limit")
    n.add_argument("--follow-up", dest="follow_up", metavar="RUN",
                   help="follow up a merged run: reuse its approved spec and skip the plan gates while the diff "
                        "stays within routing.quick_lane limits")
    for name in ("next", "verify", "pr", "triage", "ticket", "clean"):
        x = s.add_parser(name)
        x.add_argument("run")
    rf = s.add_parser("refresh", help="merge origin/<base> into a run's branch when `factory next` says so")
    rf.add_argument("run")
    s.add_parser("conflicts", help="predict conflicts between active runs' branches (git merge-tree)")
    ap = s.add_parser("autopilot", help="start ready epic items and resume runs that have no live session")
    ap.add_argument("--epic", help="only this epic (it still needs `factory epic autopilot <epic> on`)")
    ap.add_argument("--interval", type=int, help="seconds between ticks (default: autopilot.interval_seconds)")
    ap.add_argument("--detach", action="store_true", help="run in the background")
    ap.add_argument("--once", action="store_true", help="one tick, then exit")
    ap.add_argument("--stop", action="store_true", help="stop the running autopilot")
    ap.add_argument("--status", action="store_true", help="show the autopilot's last tick")
    c = s.add_parser("cancel")
    c.add_argument("run")
    c.add_argument("--reason", default="")
    w = s.add_parser("show")
    w.add_argument("run")
    w.add_argument("what", choices=SHOW)
    w.add_argument("--html", action="store_true",
                   help="spec only: write a self-contained HTML plan review page and print its path")
    w.add_argument("--out", help="with --html: where to write it (default: next to the run's records)")
    u = s.add_parser("submit")
    u.add_argument("run")
    u.add_argument("kind", choices=["discovery", "answers", "spec", "build-report", "pr-summary"])
    u.add_argument("--file", default="-")
    u.add_argument("--meta", help="JSON file (spec: plan.json, discovery: questions list)")
    r = s.add_parser("plan-review")
    r.add_argument("run")
    r.add_argument("spec_hash")
    r.add_argument("--file", default="-")
    v = s.add_parser("review")
    v.add_argument("run")
    v.add_argument("reviewer", choices=list(fl.REVIEWERS))
    v.add_argument("sha")
    v.add_argument("--file", default="-")
    f = s.add_parser("feedback", help="record human feedback on the plan or the code")
    f.add_argument("run")
    f.add_argument("target", choices=["plan", "code", "pr"])
    f.add_argument("--file", default="-")
    a = s.add_parser("approve", help="human only: run this from your own terminal")
    a.add_argument("target")
    a.add_argument("code")
    s.add_parser("status")
    y = s.add_parser("sync", help="ask the PR host which PRs are merged")
    y.add_argument("run", nargs="?")
    e = s.add_parser("epic")
    es = e.add_subparsers(dest="ecmd", required=True)
    en = es.add_parser("new")
    en.add_argument("--title", required=True)
    en.add_argument("--intake", default="-")
    ep = es.add_parser("plan")
    ep.add_argument("epic")
    ep.add_argument("--file", default="-")
    sh = es.add_parser("show")
    sh.add_argument("epic")
    dp = es.add_parser("dispatch")
    dp.add_argument("epic")
    dp.add_argument("--limit", type=int)
    dp.add_argument("--launch", action="store_true")
    au = es.add_parser("autopilot", help="let `factory autopilot` start and resume this epic's runs")
    au.add_argument("epic")
    au.add_argument("state", choices=["on", "off"])
    b = s.add_parser("dashboard")
    b.add_argument("--port", type=int, default=8787)
    b.add_argument("--repo", action="append", help="repository path (repeatable); default: current")
    b.add_argument("--detach", action="store_true")
    return p


def launch(run, really: bool):
    argv = fl.launch_command(run)
    shown = f'cd "{run.wt}" && claude --bg --name factory-{run.id} "/factory:run {run.id}"'
    if really:
        try:
            p = subprocess.run(argv, cwd=run.wt, capture_output=True, text=True, timeout=60)
            if p.returncode == 0:
                run.event("launched", "background session")
                print(p.stdout.strip())
                return
            print(f"could not launch automatically: {p.stderr.strip()}", file=sys.stderr)
        except (FileNotFoundError, subprocess.TimeoutExpired) as e:
            print(f"could not launch automatically: {e}", file=sys.stderr)
    print(f"start it with:\n  {shown}")


def out(obj):
    print(json.dumps(obj, indent=2))


def doctor(store: fl.Store, offline: bool) -> int:
    results = []

    def report(level, text):
        results.append(level)
        print(f"{ {'ok': '  ok  ', 'warn': ' warn ', 'fail': ' FAIL '}[level] } {text}")

    report("ok", f"repository {store.main}")
    if (store.main / fl.CONFIG_PATH).exists():
        report("ok", f"{fl.CONFIG_PATH} found")
    else:
        report("fail", f"{fl.CONFIG_PATH} missing: run /factory:init")
    try:
        cfg = store.config()
        report("ok", "configuration is valid")
    except fl.FactoryError as e:
        report("fail", str(e))
        return 1
    shown = [e["cmd"] + (f" (when {', '.join(e['paths'])} change)" if e["paths"] else "") for e in fl.verify_entries(cfg)]
    report("ok" if cfg["verify"] else "fail",
           f"verify: {'; '.join(shown)}" if cfg["verify"] else "verify commands are not set")
    if fl.git_supports_merge_tree():
        report("ok", "git supports merge-tree --write-tree: conflicts are predicted and refreshes checked")
    else:
        report("warn", "git is older than 2.38: conflicts between runs are not predicted; upgrade git")
    base = cfg["base_branch"]
    if fl.git(["rev-parse", "--verify", "--quiet", base], store.main, check=False) or \
            fl.git(["rev-parse", "--verify", "--quiet", f"origin/{base}"], store.main, check=False):
        report("ok", f"base branch {base} exists")
    else:
        report("fail", f"base branch {base} not found locally or on origin")
    pr = cfg["pr"]["provider"]
    if pr == "github":
        if not shutil.which("gh"):
            report("fail", "pr.provider is github but the gh CLI is not installed")
        elif not offline:
            p = subprocess.run(["gh", "auth", "status"], capture_output=True, text=True)
            report("ok" if p.returncode == 0 else "fail",
                   "gh is signed in" if p.returncode == 0 else "gh is not signed in: run gh auth login")
    elif pr == "command":
        exe = cfg["pr"]["command"][0]
        found = shutil.which(exe) or (store.main / exe).exists()
        report("ok" if found else "fail", f"pr command {exe} " + ("found" if found else "not found"))
    else:
        report("warn", f"pr.provider is {pr}: no pull request is opened automatically")
    if pr != "none" and not fl.git(["remote"], store.main, check=False):
        report("fail", "no git remote: pushing the branch will fail")
    tr = cfg["tracker"]["provider"]
    if tr == "none":
        report("warn", "tracker.provider is none: no tickets are created")
    else:
        import tracker
        try:
            p = tracker.provider(store)
            report("ok", f"tracker {tr} configured" + ("" if offline else f", signed in as {p.ping()}"))
        except fl.FactoryError as e:
            report("fail", str(e))
    report("ok" if shutil.which("claude") else "warn",
           "claude CLI on PATH" if shutil.which("claude") else "claude CLI not on PATH: --launch will not work")
    for lock in store.stale_locks():
        report("warn", f"stale lock {lock.name} (removed automatically on next use)")
    return 1 if "fail" in results else 0


def main(argv) -> int:
    a = parser().parse_args(argv)
    try:
        if a.cmd == "dashboard":
            import dashboard
            return dashboard.serve(a.repo or ["."], a.port, a.detach)
        store = fl.Store()
        if a.cmd == "init":
            path = store.main / fl.CONFIG_PATH
            if path.exists():
                print(f"{path} already exists")
                return 0
            cfg = json.loads(json.dumps(fl.DEFAULT_CONFIG))
            cfg["verify"] = detect_verify(store.main)
            head = fl.git(["symbolic-ref", "--quiet", "--short", "refs/remotes/origin/HEAD"],
                          store.main, check=False)
            cfg["base_branch"] = head.split("/", 1)[1] if "/" in head else (
                fl.git(["branch", "--show-current"], store.main) or "main")
            fl.write_json(path, cfg)
            store._exclude()
            store.root.mkdir(parents=True, exist_ok=True)
            print(f"wrote {path}\nbase_branch={cfg['base_branch']} verify={cfg['verify'] or 'NOT DETECTED, set it'}")
        elif a.cmd == "doctor":
            return doctor(store, a.offline)
        elif a.cmd == "new":
            run = store.create_run(a.title, read_input(a.intake), base=a.base, ticket=a.ticket,
                                   lane="quick" if a.quick else "full", follow_up=a.follow_up)
            out({"run": run.id, "worktree": str(run.wt), "branch": run.meta["branch"], "ticket": a.ticket})
            if a.launch:
                launch(run, True)
        elif a.cmd == "next":
            # The only caller of next() that may change the lane: a quick run whose head breaks a
            # limit moves to the full lane, and a follow-up whose head breaks one is marked to go
            # through the plan gates, before its next step is decided. next() itself stays a read.
            run = store.run(a.run)
            run.reroute()
            out(run.next())
        elif a.cmd == "triage":
            run = store.run(a.run)
            # Not inside Run.triage(): that dict goes verbatim into `next` and the reviewer prompts.
            out({**run.triage(), "quick_lane": run.quick_lane()})
        elif a.cmd == "ticket":
            import tracker
            out(tracker.ensure_ticket(store.run(a.run)))
        elif a.cmd == "clean":
            store.run(a.run).clean()
            print(f"removed the worktree of {a.run}; its records are kept")
        elif a.cmd == "cancel":
            store.run(a.run).cancel(a.reason)
            print(f"cancelled {a.run}")
        elif a.cmd == "show":
            run = store.run(a.run)
            if a.html:
                if a.what != "spec":
                    raise fl.FactoryError("--html works with spec only")
                import board
                path = Path(a.out).resolve() if a.out else run.dir / "review.html"
                fl.write_text(path, board.review_html(run))
                print(path)
                return 0
            if a.what in ("intake", "discovery", "answers", "spec", "build-report", "pr-body"):
                print(run.text(f"{a.what}.md") or "(none)")
            elif a.what == "plan":
                out({"spec_hash": (run.spec_hash() or "")[:8], **run.data("plan.json", {})})
            elif a.what == "questions":
                out(run.questions())
            elif a.what in ("plan-reviews", "feedback", "ticket"):
                out(run.data(f"{a.what}.json", [] if a.what != "ticket" else None))
            elif a.what == "reviews":
                out([fl.read_json(p) for p in sorted((run.art / "reviews").glob("*.json"))])
            elif a.what == "verify-log":
                logs = sorted((run.art / "verify").glob("*.log"), key=lambda p: p.stat().st_mtime)
                print(logs[-1].read_text(encoding="utf-8") if logs else "(none)")
        elif a.cmd == "submit":
            run = store.run(a.run)
            run.submit(a.kind, read_input(a.file), read_input(a.meta) if a.meta else None)
            print(f"submitted {a.kind}" + (f" spec_hash={run.spec_hash()[:8]}" if a.kind == "spec" else ""))
        elif a.cmd == "plan-review":
            store.run(a.run).plan_review(a.spec_hash, read_input(a.file))
            print("plan review recorded")
        elif a.cmd == "review":
            store.run(a.run).review(a.reviewer, a.sha, read_input(a.file))
            print("review recorded")
        elif a.cmd == "verify":
            rec = store.run(a.run).verify()
            out(rec)
            return 0 if rec["passed"] else 1
        elif a.cmd == "pr":
            out(store.run(a.run).open_pr())
        elif a.cmd == "refresh":
            rec = store.run(a.run).refresh()
            out(rec)
            if rec["state"] == "conflict":
                print("conflicts left for the builder: run `factory next " + a.run + "`", file=sys.stderr)
        elif a.cmd == "conflicts":
            out(fl.predict_conflicts(store))
        elif a.cmd == "autopilot":
            import autopilot
            if a.stop:
                return autopilot.stop(store)
            if a.status:
                out(autopilot.status(store) or {"running": False})
                return 0
            if a.detach:
                return autopilot.detach(store, a.epic, a.interval)
            pilot = autopilot.Autopilot(store, a.epic, a.interval)
            if a.once:
                pilot.claim()
                try:
                    out(pilot.tick())
                finally:
                    pilot.write(stopped=fl.now())
                return 0
            pilot.forever()
        elif a.cmd == "feedback":
            store.run(a.run).feedback(a.target, read_input(a.file).strip())
            print("feedback recorded")
        elif a.cmd == "approve":
            # Agent shells never have a terminal. This is a speed bump, not a security boundary.
            if not (sys.stdin.isatty() and sys.stdout.isatty()):
                raise fl.FactoryError("approve only works in your own terminal, or type /factory:approve "
                                      "in Claude Code")
            print(f"approved: {fl.approve_any(store, a.target, a.code, 'terminal')}")
        elif a.cmd == "sync":
            runs = [store.run(a.run)] if a.run else store.runs()
            for r in runs:
                try:
                    if r.sync():
                        print(f"{r.id}: merged")
                except (fl.FactoryError, OSError) as e:
                    print(f"{r.id}: {e}", file=sys.stderr)
        elif a.cmd == "status":
            for r in store.runs():
                try:
                    n = r.next()
                except fl.FactoryError as e:
                    print(f"{r.id:36} error: {e}")
                    continue
                ticket = (r.data("ticket.json") or {}).get("key") or r.meta.get("ticket") or ""
                flag = "  <- needs you: " + n.get("approval_command", n.get("why", "")) if n.get("needs_human") else ""
                print(f"{r.id:36} {ticket:12} {n['stage']:24}{flag}")
            for e in fl.Epic.all(store):
                s = e.summary()
                print(f"{e.id:36} {s['merged']}/{s['total']} merged" + ("  autopilot" if s["autopilot"] else "")
                      + (f"  <- approve: {s['approval_command']}" if s["approval_command"] else ""))
            import autopilot
            cur = autopilot.status(store)
            if cur:
                print(f"autopilot: {'running' if cur['alive'] else 'stopped'}, last tick {cur.get('last_tick') or 'none'}"
                      + (f", errors: {'; '.join(cur['errors'])}" if cur.get("errors") else ""))
        elif a.cmd == "epic":
            if a.ecmd == "new":
                e = fl.Epic.create(store, a.title, read_input(a.intake))
                out({"epic": e.id})
            elif a.ecmd == "plan":
                e = fl.Epic(store, a.epic)
                e.submit_plan(read_input(a.file))
                print(f"epic plan recorded. Human approval: /factory:approve {e.id} {e.plan_hash()[:8]}")
            elif a.ecmd == "show":
                e = fl.Epic(store, a.epic)
                summary = e.summary()
                mine = {i["run"] for i in summary["items"] if i["run"]}
                pairs = [p for p in fl.predict_conflicts(store)["pairs"] if p["a"] in mine or p["b"] in mine]
                out({**summary, "conflicts": pairs, "intake": (e.dir / "intake.md").read_text(encoding="utf-8")})
            elif a.ecmd == "autopilot":
                e = fl.Epic(store, a.epic)
                e.set_autopilot(a.state == "on")
                import autopilot
                cur = autopilot.status(store)
                print(f"autopilot {a.state} for {e.id}" + (
                    "" if a.state == "off" or (cur and cur["alive"]) else
                    "; start it with `factory autopilot --detach`"))
            elif a.ecmd == "dispatch":
                e = fl.Epic(store, a.epic)
                created = e.dispatch(limit=a.limit)
                if not created:
                    print("nothing ready to dispatch")
                for run in created:
                    print(f"{run.meta['item']} -> run {run.id}")
                    launch(run, a.launch)
        return 0
    except (fl.FactoryError, json.JSONDecodeError, OSError) as e:
        print(f"factory: {e}", file=sys.stderr)
        return 2
