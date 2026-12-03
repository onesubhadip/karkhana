"""End-to-end tests of gates, hooks, epics and dashboard against real temporary git repos.

Agents are simulated by calling the same CLI they use. Run: python3 tests/test_factory.py
"""
import contextlib
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "lib"))
import board  # noqa: E402
import factorylib as fl  # noqa: E402
from test_web import Web  # noqa: E402,F401  (the board's static checks run with the rest)

CLI = [sys.executable, str(ROOT / "bin" / "factory")]
HOOK = [sys.executable, str(ROOT / "lib" / "hooks.py")]
PLAN = {"touched_paths": ["src/"], "acceptance_criteria": ["it works"]}
SPEC = "# Spec\n## Goal\nx\n## Non-goals\nx\n## Design\nx\n## Tasks\n1. x\n## Test plan\nx\n"
REPORT = "## Changes\nbuilt\n## Tests run\n./gradlew test: ok\n"
OK = {"verdict": "approve", "summary": "fine", "findings": []}
BAD = {"verdict": "changes_requested", "summary": "no",
       "findings": [{"severity": "major", "title": "bug", "detail": "null input -> NPE"}]}
QUICK_CRITERIA = ["greet() returns hello", "greet is covered by a test"]
QUICK_INTAKE = "Add a greeting helper to src.\n\n## Acceptance criteria\n" + "".join(f"- {c}\n" for c in QUICK_CRITERIA)
FOLLOW_INTAKE = "Also log each greeting.\n\n## Acceptance criteria\n- greetings are logged\n- it works\n"
# A spec that folds the follow-up request into the parent's.
FOLD_PLAN = {"touched_paths": ["src/"], "acceptance_criteria": ["it works", "greetings are logged"]}


def numbered_lines(n):
    """n distinct lines of text: a diff of exactly n changed lines when added to a new file."""
    return "".join(f"line {i}\n" for i in range(n))


def verdict_for(reviewer, v, n_criteria=1):
    """The code reviewer must account for every acceptance criterion."""
    if reviewer != "code" or "criteria" in v:
        return v
    status = "met" if v["verdict"] == "approve" else "unmet"
    return {**v, "criteria": [{"status": status, "evidence": "ATest#works"}] * n_criteria}


def sh(args, cwd, stdin=None, ok=True):
    p = subprocess.run(args, cwd=cwd, input=stdin, capture_output=True, text=True)
    if ok and p.returncode != 0:
        raise AssertionError(f"{args} -> {p.returncode}\n{p.stdout}\n{p.stderr}")
    return p


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.repo = Path(self.tmp.name).resolve() / "repo"
        self.repo.mkdir()
        for c in (["init", "-q", "-b", "main"], ["config", "user.email", "t@t"], ["config", "user.name", "t"]):
            sh(["git", *c], self.repo)
        (self.repo / "src").mkdir()
        (self.repo / "src" / "A.java").write_text("class A {}\n")
        sh(["git", "add", "-A"], self.repo)
        sh(["git", "commit", "-qm", "init"], self.repo)
        self.f("init")
        self.configure(verify=["test ! -f src/broken"], pr={"provider": "none"})

    def tearDown(self):
        self.tmp.cleanup()

    def configure(self, **kw):
        p = self.repo / ".claude" / "factory.json"
        c = json.loads(p.read_text())
        c.update(kw)
        p.write_text(json.dumps(c))

    def f(self, *args, cwd=None, stdin=None, ok=True):
        return sh([*CLI, *args], cwd or self.repo, stdin, ok)

    def new(self, title="add thing"):
        d = json.loads(self.f("new", "--title", title, stdin="please add a thing").stdout)
        return d["run"], Path(d["worktree"])

    def nxt(self, run):
        return json.loads(self.f("next", run).stdout)

    def file(self, wt, name, data):
        p = wt / ".factory-work" / name
        p.parent.mkdir(exist_ok=True)
        p.write_text(data if isinstance(data, str) else json.dumps(data))
        return str(p)

    def spec(self, run, wt, text=SPEC, plan=PLAN):
        self.f("submit", run, "spec", "--file", self.file(wt, "spec.md", text),
               "--meta", self.file(wt, "plan.json", plan))

    def plan_review(self, run, verdict=OK):
        self.f("plan-review", run, self.nxt(run)["spec_hash"], stdin=json.dumps(verdict))

    def discover(self, run, questions=()):
        wt = Path(self.nxt(run)["worktree"])
        self.f("submit", run, "discovery", "--file", self.file(wt, "d.md", "found"),
               "--meta", self.file(wt, "q.json", list(questions)))

    def human(self, command, cwd=None):
        """What happens when the user types the approval command in Claude Code."""
        ev = {"cwd": str(cwd or self.repo), "prompt": command, "hook_event_name": "UserPromptSubmit"}
        return sh([*HOOK, "prompt"], self.repo, json.dumps(ev)).stdout

    def commit(self, wt, path, body):
        (wt / path).parent.mkdir(parents=True, exist_ok=True)
        (wt / path).write_text(body)
        sh(["git", "add", "-A"], wt)
        sh(["git", "commit", "-qm", path], wt)

    def report(self, run, wt):
        self.f("submit", run, "build-report", "--file", self.file(wt, "b.md", REPORT))

    def to_build(self, title="add thing"):
        run, wt = self.new(title)
        self.discover(run)
        self.spec(run, wt)
        self.plan_review(run)
        self.human(self.nxt(run)["approval_command"])
        self.assertEqual("build", self.nxt(run)["stage"])
        return run, wt

    def review_all(self, run, verdicts=None):
        n = self.nxt(run)
        self.assertEqual("review", n["stage"], n)
        for a in n["agents"]:
            r = a.split(":")[1].split("-")[0]
            self.f("review", run, r, n["sha"], stdin=json.dumps(verdict_for(r, (verdicts or {}).get(r, OK))))


class Pipeline(Base):
    def test_happy_path_with_every_gate(self):
        run, wt = self.new()
        self.assertEqual("discovery", self.nxt(run)["stage"])
        self.discover(run, ["which desk?"])
        self.assertEqual("awaiting_input", self.nxt(run)["stage"])
        self.f("submit", run, "answers", stdin="rates desk")
        self.spec(run, wt)
        self.assertEqual("plan_review", self.nxt(run)["stage"])
        self.assertNotEqual(0, self.f("pr", run, ok=False).returncode)
        self.plan_review(run)
        gate = self.nxt(run)
        self.assertEqual("awaiting_plan_approval", gate["stage"])
        self.assertIn("block", self.human(f"/factory:approve {run} 00000000"))
        self.human(gate["approval_command"])
        self.commit(wt, "src/b.py", "import subprocess\n")
        self.assertEqual("build", self.nxt(run)["stage"], "commits without a report are not a finished build")
        self.report(run, wt)
        self.assertEqual("verify", self.nxt(run)["stage"])
        self.f("verify", run)
        n = self.nxt(run)
        self.assertEqual(["factory:code-reviewer", "factory:security-reviewer"], n["agents"])
        self.review_all(run)
        self.assertEqual("pr", self.nxt(run)["stage"])
        self.f("pr", run)
        gate = self.nxt(run)
        self.assertEqual("awaiting_merge", gate["stage"])
        body = self.f("show", run, "pr-body").stdout
        for evidence in ("it works", "security review: **approve**", "Human approval", "jvm review: skipped"):
            self.assertIn(evidence, body)
        self.assertNotIn("security review: skipped", body)
        self.human(gate["approval_command"])
        self.assertEqual("done", self.nxt(run)["stage"])

    def test_changed_spec_loses_approval(self):
        run, wt = self.to_build()
        self.f("feedback", run, "plan", stdin="use the cache instead")
        self.assertTrue(self.nxt(run)["revise"])
        self.spec(run, wt, SPEC + "v2")
        self.assertEqual("plan_review", self.nxt(run)["stage"])

    def test_new_commit_makes_reviews_stale_and_failures_are_capped(self):
        self.configure(max_fix_rounds=2)
        run, wt = self.to_build()
        for i in range(2):
            self.commit(wt, f"src/c{i}.py", "import subprocess\n")
            self.report(run, wt)
            self.f("verify", run)
            self.review_all(run, {"security": BAD})
            n = self.nxt(run)
            if i == 0:
                self.assertEqual(("build", "address review findings"), (n["stage"], n["reason"]))
        self.assertEqual("fix_stuck", n["stage"])
        self.human(n["approval_command"])
        self.assertEqual("build", self.nxt(run)["stage"])
        old = self.nxt(run)["base_sha"]
        self.assertNotEqual(0, self.f("review", run, "code", old, stdin=json.dumps(OK), ok=False).returncode)

    def test_failing_verification_returns_to_builder(self):
        run, wt = self.to_build()
        self.commit(wt, "src/broken", "x")
        self.report(run, wt)
        self.assertEqual(1, self.f("verify", run, ok=False).returncode)
        self.assertEqual("fix failing verification", self.nxt(run)["reason"])

    def test_jvm_reviewer_only_when_relevant(self):
        run, wt = self.to_build()
        self.commit(wt, "src/Hot.java", "class Hot { synchronized void onTick() {} }\n")
        self.report(run, wt)
        self.f("verify", run)
        self.assertIn("factory:jvm-reviewer", self.nxt(run)["agents"])

    def test_verdicts_are_validated(self):
        run, wt = self.new()
        self.discover(run)
        self.spec(run, wt)
        h = self.nxt(run)["spec_hash"]
        lie = {**BAD, "verdict": "approve"}
        self.assertNotEqual(0, self.f("plan-review", run, h, stdin=json.dumps(lie), ok=False).returncode)

    def test_repeated_plan_rejection_escalates(self):
        self.configure(max_plan_rounds=2)
        run, wt = self.new()
        self.discover(run)
        for i in range(2):
            self.spec(run, wt, SPEC + f"v{i}")
            self.plan_review(run, BAD)
        self.assertEqual("plan_stuck", self.nxt(run)["stage"])

    def test_parallel_runs_are_isolated(self):
        a, wa = self.to_build("first feature")
        b, wb = self.to_build("second feature")
        self.assertNotEqual(wa, wb)
        self.commit(wa, "src/OnlyA.java", "class OnlyA {}\n")
        self.assertFalse((wb / "src" / "OnlyA.java").exists())
        self.assertEqual("", sh(["git", "status", "--porcelain", "--untracked-files=no"], self.repo).stdout)
        self.assertIn(a, self.f("status", cwd=wb).stdout)


class Guard(Base):
    def guard(self, cwd, tool, inp, agent=None):
        ev = {"cwd": str(cwd), "tool_name": tool, "tool_input": inp, "hook_event_name": "PreToolUse"}
        if agent:
            ev["agent_type"] = agent
        return sh([*HOOK, "guard"], self.repo, json.dumps(ev), ok=False).returncode

    def test_rules(self):
        run, wt = self.new()
        deny = lambda *a, **k: self.assertEqual(2, self.guard(*a, **k), a)
        allow = lambda *a, **k: self.assertEqual(0, self.guard(*a, **k), a)
        bash = lambda c: {"command": c}
        deny(wt, "Bash", bash(f"factory approve {run} 12345678"))
        deny(self.repo, "Bash", bash(f"/x/bin/factory approve {run} 12345678"))
        deny(self.repo, "CronCreate", {"prompt": f"/factory:approve {run} 12345678"})
        deny(wt, "Bash", bash("git push origin HEAD"))
        deny(wt, "Bash", bash("git -C . push"))
        deny(wt, "Bash", bash("gh pr merge 4 --squash"))
        allow(self.repo, "Bash", bash("git push origin main"))      # ordinary work is untouched
        deny(wt, "Bash", bash(f"factory review {run} security abc12345"))
        deny(wt, "Bash", bash(f"factory review {run} security abc12345"), agent="factory:builder")
        allow(wt, "Bash", bash(f"factory review {run} security abc12345"), agent="factory:security-reviewer")
        deny(wt, "Bash", bash(f"factory plan-review {run} abc12345"), agent="factory:planner")
        allow(wt, "Bash", bash("cat > .factory-work/v.json <<'EOF'\n{\"detail\": \"never git push or factory approve\"}\nEOF"),
              agent="factory:code-reviewer")
        deny(wt, "Bash", bash("git commit -am x"), agent="factory:code-reviewer")
        allow(wt, "Bash", bash("git commit -am x"), agent="factory:builder")
        deny(wt, "Write", {"file_path": str(wt / "src/A.java")}, agent="factory:jvm-reviewer")
        allow(wt, "Write", {"file_path": str(wt / ".factory-work/v.json")}, agent="factory:jvm-reviewer")
        allow(wt, "Edit", {"file_path": str(wt / "src/A.java")}, agent="factory:builder")
        deny(wt, "Write", {"file_path": str(self.repo / ".git/factory/runs/x/run.json")})
        deny(wt, "Write", {"file_path": str(wt / ".claude/factory.json")}, agent="factory:builder")
        deny(wt, "Bash", bash("echo {} > ../../../.git/factory/runs/x/artifacts/approvals.json"))
        # holes found in review
        deny(wt, "Write", {"file_path": str(self.repo / ".claude/factory.json")}, agent="factory:builder")
        deny(wt, "Write", {"file_path": str(self.repo / "src/A.java")}, agent="factory:builder")
        deny(wt, "Bash", bash("sed -i '' s/true/false/ ../../../.claude/factory.json"), agent="factory:builder")
        deny(wt, "Bash", bash("git commit --amend --no-edit"), agent="factory:builder")
        deny(wt, "Bash", bash("git rebase -i main"), agent="factory:builder")
        deny(wt, "Write", {"file_path": str(wt / "src/A.java")})              # orchestrator writes no code
        allow(wt, "Write", {"file_path": str(wt / ".factory-work/pr-summary.md")})
        allow(self.repo, "Write", {"file_path": str(self.repo / "src/A.java")})   # your own session elsewhere
        allow(wt, "Bash", bash("cat .claude/factory.json"), agent="factory:plan-reviewer")


class Epics(Base):
    def item(self, key, deps=(), touches=None):
        return {"key": key, "title": key, "description": "d", "depends_on": list(deps),
                "touches": touches or [f"{key}/"], "acceptance_criteria": ["ok"]}

    def epic(self, items):
        e = json.loads(self.f("epic", "new", "--title", "big", stdin="epic").stdout)["epic"]
        self.f("epic", "plan", e, stdin=json.dumps({"contracts": "c", "items": items}))
        return e

    def show(self, e):
        return json.loads(self.f("epic", "show", e).stdout)

    def test_cycle_rejected(self):
        e = json.loads(self.f("epic", "new", "--title", "big", stdin="epic").stdout)["epic"]
        bad = {"items": [self.item("a", ["b"]), self.item("b", ["a"])]}
        self.assertIn("cycle", self.f("epic", "plan", e, stdin=json.dumps(bad), ok=False).stderr)

    def test_dependencies_overlap_and_wip(self):
        self.configure(epic={"max_active": 3, "exclusive_paths": [], "hold_on_overlap": True})
        e = self.epic([self.item("api", touches=["api/"]), self.item("impl", ["api"]),
                       self.item("docs"), self.item("api2", touches=["api/v2/"]),
                       self.item("x"), self.item("y")])
        self.assertNotEqual(0, self.f("epic", "dispatch", e, ok=False).returncode)
        self.human(self.show(e)["approval_command"])
        self.f("epic", "dispatch", e)
        state = {i["key"]: i for i in self.show(e)["items"]}
        self.assertEqual(["active", "waiting", "active", "held", "active", "ready"],
                         [state[k]["state"] for k in ("api", "impl", "docs", "api2", "x", "y")])



class Contracts(Base):
    """The CLI enforces a quality floor, whatever model is writing."""

    def test_spec_needs_its_sections(self):
        run, wt = self.new()
        self.discover(run)
        p = self.f("submit", run, "spec", "--file", self.file(wt, "s.md", "# spec\njust do it"),
                   "--meta", self.file(wt, "p.json", PLAN), ok=False)
        self.assertNotEqual(0, p.returncode)
        self.assertIn("Goal", p.stderr)
        self.assertIn("Test plan", p.stderr)

    def test_build_report_lists_tests(self):
        run, wt = self.to_build()
        self.commit(wt, "src/B.java", "class B {}\n")
        p = self.f("submit", run, "build-report", "--file", self.file(wt, "b.md", "built it"), ok=False)
        self.assertIn("Tests run", p.stderr)

    def test_code_review_accounts_for_every_criterion(self):
        run, wt = self.new()
        self.discover(run)
        self.spec(run, wt, plan={**PLAN, "acceptance_criteria": ["a", "b"]})
        self.plan_review(run)
        self.human(self.nxt(run)["approval_command"])
        self.commit(wt, "src/B.java", "class B {}\n")
        self.report(run, wt)
        self.f("verify", run)
        n = self.nxt(run)
        self.assertEqual(["a", "b"], n["acceptance_criteria"])
        review = lambda v: self.f("review", run, "code", n["sha"], stdin=json.dumps(v), ok=False)
        self.assertIn("criteria", review(OK).stderr)
        half = {**OK, "criteria": [{"status": "met", "evidence": "T#a"}, {"status": "untested", "evidence": "none"}]}
        self.assertIn("unmet or untested", review(half).stderr)
        self.assertEqual(0, review(verdict_for("code", OK, 2)).returncode)

    def test_serious_findings_need_a_scenario(self):
        run, wt = self.new()
        self.discover(run)
        self.spec(run, wt)
        vague = {"verdict": "changes_requested", "summary": "s", "findings": [{"severity": "blocker", "title": "bad"}]}
        p = self.f("plan-review", run, self.nxt(run)["spec_hash"], stdin=json.dumps(vague), ok=False)
        self.assertIn("failure scenario", p.stderr)

    def test_questions_are_structured_for_the_user(self):
        run, wt = self.new()
        self.discover(run, [{"question": "Which desk?", "options": ["Rates", "FX"], "recommended": "Rates"}, "Old style?"])
        n = self.nxt(run)
        self.assertEqual("ask_user", n["action"])
        self.assertEqual(["Rates", "FX"], n["questions"][0]["options"])
        self.assertEqual("Old style?", n["questions"][1]["question"])

    def test_agent_steps_carry_their_exact_prompt(self):
        run, wt = self.new()
        n = self.nxt(run)
        self.assertIn(run, n["prompt"])
        self.assertIn(str(wt), n["prompt"])


class Escalation(Base):
    def build_and_reject(self):
        run, wt = self.to_build()
        self.commit(wt, "src/b.py", "import subprocess\n")
        self.report(run, wt)
        self.f("verify", run)
        self.review_all(run, {"security": BAD})
        self.assertEqual("address review findings", self.nxt(run)["reason"])
        return run, wt

    def test_builder_dispute_goes_to_the_human(self):
        run, wt = self.build_and_reject()
        self.report(run, wt)                       # disputes, no new commit
        n = self.nxt(run)
        self.assertEqual(("disputed", "human"), (n["stage"], n["action"]))
        self.assertEqual("bug", n["findings"][0]["title"])
        self.human(n["approval_command"])
        self.assertEqual("pr", self.nxt(run)["stage"])
        self.f("pr", run)
        self.assertIn("overridden by a human", self.f("show", run, "pr-body").stdout)
        _, g = Board.card(self, run)
        self.assertEqual("overridden", g["security"])

    def test_disputed_failing_checks_are_rerun_on_approval(self):
        run, wt = self.to_build()
        self.commit(wt, "src/broken", "x")
        self.report(run, wt)
        self.f("verify", run, ok=False)
        self.report(run, wt)
        n = self.nxt(run)
        self.assertEqual("disputed", n["stage"])
        self.human(n["approval_command"])
        n = self.nxt(run)
        self.assertEqual(("verify", True), (n["stage"], n.get("rerun")))

    def test_feedback_on_code_returns_to_builder(self):
        run, wt = self.build_and_reject()
        self.f("feedback", run, "code", stdin="keep the old API")
        n = self.nxt(run)
        self.assertEqual(["keep the old API"], n["human_feedback"])

    def test_agent_that_never_submits_is_escalated(self):
        run, wt = self.new()
        ev = {"cwd": str(wt), "hook_event_name": "SubagentStart", "agent_type": "factory:analyst"}
        for i in range(3):
            self.assertEqual("agent", self.nxt(run)["action"])
            sh([*HOOK, "track"], wt, json.dumps({**ev, "agent_id": f"a{i}"}))
        n = self.nxt(run)
        self.assertEqual(("stalled", "factory:analyst"), (n["stage"], n["agent"]))
        self.human(n["approval_command"])
        self.assertEqual(("discovery", "agent"), (self.nxt(run)["stage"], self.nxt(run)["action"]))


class FakeJira:
    """Just enough of the Jira REST API to check what the factory sends."""

    def __init__(self, fail=None):
        self.calls, self.n, self.fail = [], 0, fail
        jira = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def reply(self, code, body):
                data = json.dumps(body).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def handle_any(self, method):
                n = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(n)) if n else None
                jira.calls.append((method, self.path, body, self.headers.get("Authorization")))
                if jira.fail:
                    return self.reply(jira.fail, {"errorMessages": ["nope"]})
                if self.path.endswith("/issue"):
                    jira.n += 1
                    return self.reply(201, {"key": f"PRICE-{jira.n}"})
                if self.path.endswith("/transitions") and method == "GET":
                    return self.reply(200, {"transitions": [
                        {"id": "11", "name": "Start", "to": {"name": "In Progress"}},
                        {"id": "21", "name": "Send to review", "to": {"name": "In Review"}},
                        {"id": "31", "name": "Done", "to": {"name": "Done"}}]})
                if self.path.endswith("/myself"):
                    return self.reply(200, {"displayName": "Factory Bot"})
                return self.reply(204 if method == "POST" and "transitions" in self.path else 201, {})

            def do_GET(self):
                self.handle_any("GET")

            def do_POST(self):
                self.handle_any("POST")

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()

    def find(self, method, suffix):
        return [c for c in self.calls if c[0] == method and c[1].endswith(suffix)]


class Tracker(Base):
    def setUp(self):
        super().setUp()
        self.env = {k: os.environ.get(k) for k in ("JIRA_EMAIL", "JIRA_API_TOKEN", "JIRA_BASE_URL")}
        os.environ.update(JIRA_EMAIL="bot@example.com", JIRA_API_TOKEN="t0ken")

    def tearDown(self):
        for k, v in self.env.items():
            os.environ.pop(k, None) if v is None else os.environ.__setitem__(k, v)
        if getattr(self, "jira", None):
            self.jira.close()
        super().tearDown()

    def use_jira(self, required=True, fail=None):
        self.jira = FakeJira(fail)
        self.configure(tracker={"provider": "jira", "required": required,
                                "jira": {"base_url": self.jira.url, "project": "PRICE"}})

    def test_ticket_created_after_approval_and_moved_with_the_pr(self):
        self.use_jira()
        run, wt = self.new()
        self.discover(run)
        self.spec(run, wt)
        self.plan_review(run)
        self.human(self.nxt(run)["approval_command"])
        n = self.nxt(run)
        self.assertEqual(("ticket", f"factory ticket {run}"), (n["stage"], n["command"]))
        self.f("ticket", run)
        (_, _, body, auth), = self.jira.find("POST", "/rest/api/3/issue")
        self.assertEqual("PRICE", body["fields"]["project"]["key"])
        self.assertEqual("doc", body["fields"]["description"]["type"])
        self.assertIn("it works", json.dumps(body["fields"]["description"]))
        self.assertEqual(["factory"], body["fields"]["labels"])
        self.assertTrue(auth.startswith("Basic "))
        self.assertEqual({"transition": {"id": "11"}}, self.jira.find("POST", "/transitions")[0][2])
        self.assertEqual("build", self.nxt(run)["stage"])
        self.commit(wt, "src/B.java", "class B {}\n")
        self.report(run, wt)
        self.f("verify", run)
        self.review_all(run)
        self.f("pr", run)
        self.assertTrue(self.f("show", run, "pr-body").stdout.count("PRICE-1"))
        self.assertEqual({"transition": {"id": "21"}}, self.jira.find("POST", "/transitions")[-1][2])
        self.human(self.nxt(run)["approval_command"])
        self.assertEqual({"transition": {"id": "31"}}, self.jira.find("POST", "/transitions")[-1][2])
        self.assertEqual("PRICE-1", Board.card(self, run)[0]["ticket"]["key"])

    def test_existing_ticket_is_linked_not_created(self):
        self.use_jira()
        d = json.loads(self.f("new", "--title", "linked", "--ticket", "PRICE-77", stdin="do it").stdout)
        run, wt = d["run"], Path(d["worktree"])
        self.discover(run)
        self.spec(run, wt)
        self.plan_review(run)
        self.human(self.nxt(run)["approval_command"])
        self.assertEqual("PRICE-77", json.loads(self.f("ticket", run).stdout)["key"])
        self.assertEqual([], self.jira.find("POST", "/rest/api/3/issue"))
        self.assertEqual(1, len(self.jira.find("POST", "/issue/PRICE-77/comment")))

    def test_required_tracker_blocks_and_optional_does_not(self):
        self.use_jira(fail=401)
        run, wt = self.new()
        self.discover(run)
        self.spec(run, wt)
        self.plan_review(run)
        self.human(self.nxt(run)["approval_command"])
        p = self.f("ticket", run, ok=False)
        self.assertEqual(2, p.returncode)
        self.assertIn("credentials", p.stderr)
        self.assertEqual("ticket", self.nxt(run)["stage"])
        self.configure(tracker={"provider": "jira", "required": False,
                                "jira": {"base_url": self.jira.url, "project": "PRICE"}})
        self.f("ticket", run)
        self.assertEqual("build", self.nxt(run)["stage"])

    def test_missing_credentials_are_explained(self):
        self.use_jira()
        os.environ.pop("JIRA_API_TOKEN")
        run, _ = self.to_ticket()
        self.assertIn("JIRA_API_TOKEN", self.f("ticket", run, ok=False).stderr)

    def to_ticket(self):
        run, wt = self.new()
        self.discover(run)
        self.spec(run, wt)
        self.plan_review(run)
        self.human(self.nxt(run)["approval_command"])
        return run, wt

    def test_epic_items_share_one_epic_ticket(self):
        self.use_jira()
        item = lambda k: {"key": k, "title": k, "description": "d", "depends_on": [], "touches": [f"{k}/"],
                          "acceptance_criteria": ["ok"]}
        e = json.loads(self.f("epic", "new", "--title", "big", stdin="epic").stdout)["epic"]
        self.f("epic", "plan", e, stdin=json.dumps({"items": [item("a"), item("b")]}))
        self.human(json.loads(self.f("epic", "show", e).stdout)["approval_command"])
        self.f("epic", "dispatch", e)
        for run in fl.Store(str(self.repo)).runs():
            wt = run.wt
            self.discover(run.id)
            self.spec(run.id, wt)
            self.plan_review(run.id)
            self.human(self.nxt(run.id)["approval_command"])
            self.f("ticket", run.id)
        issues = [c[2]["fields"] for c in self.jira.find("POST", "/rest/api/3/issue")]
        self.assertEqual(["Epic", "Story", "Story"], [f["issuetype"]["name"] for f in issues])
        self.assertEqual([None, "PRICE-1", "PRICE-1"], [f.get("parent", {}).get("key") for f in issues])

    def test_full_run_ticket_body_unchanged(self):
        self.configure(tracker={"provider": "command", "command": {"create": ["echo", "PRICE-9 https://t.example/9"]}})
        run, _ = self.to_ticket()
        self.f("ticket", run)
        body = (self.repo / ".git" / "factory" / "runs" / run / "artifacts" / "ticket-body.md").read_text()
        self.assertEqual(f"x\n\n## Acceptance criteria\n- it works\n\n"
                         f"Delivered by software factory run `{run}` on branch `factory/{run}`.\n"
                         "The approved spec and every review are attached to the pull request.", body)

    def test_doctor_reports_tracker_and_config(self):
        self.use_jira()
        p = self.f("doctor", ok=False)
        self.assertIn("signed in as Factory Bot", p.stdout)
        self.configure(max_fix_rounds=0)
        p = self.f("doctor", ok=False)
        self.assertEqual(1, p.returncode)
        self.assertIn("max_fix_rounds", p.stdout)


class Robustness(Base):
    def test_dead_holders_lock_is_broken(self):
        store = fl.Store(str(self.repo))
        lock = store.root / "locks" / "create.lock"
        lock.parent.mkdir(parents=True, exist_ok=True)
        dead = subprocess.Popen(["true"])
        dead.wait()
        lock.write_text(f"{dead.pid} 0")
        run, _ = self.new()
        self.assertTrue(run)

    def test_lock_is_reentrant(self):
        store = fl.Store(str(self.repo))
        with store.lock("x"), store.lock("x"):
            pass
        self.assertFalse((store.root / "locks" / "x.lock").exists())

    def test_verify_is_time_limited(self):
        self.configure(verify=["sleep 30"], verify_timeout_seconds=1)
        run, wt = self.to_build()
        self.commit(wt, "src/B.java", "class B {}\n")
        self.report(run, wt)
        started = time.time()
        self.f("verify", run, ok=False)
        self.assertLess(time.time() - started, 15)
        self.assertIn("killed after 1s", self.f("show", run, "verify-log").stdout)

    def test_approve_needs_a_terminal(self):
        run, wt = self.new()
        self.discover(run)
        self.spec(run, wt)
        self.plan_review(run)
        code = self.nxt(run)["approval_command"].split()[-1]
        p = self.f("approve", run, code, ok=False)
        self.assertIn("your own terminal", p.stderr)
        self.assertEqual("awaiting_plan_approval", self.nxt(run)["stage"])

    def test_invalid_config_is_explained(self):
        self.configure(pr={"provider": "gitlab"})
        run_p = self.f("new", "--title", "x", stdin="y", ok=False)
        self.assertIn("pr.provider", run_p.stderr)

    def test_finished_runs_can_be_cleaned_up(self):
        run, wt = self.new()
        self.assertNotEqual(0, self.f("clean", run, ok=False).returncode)
        self.f("cancel", run, "--reason", "not needed")
        self.f("clean", run)
        self.assertFalse(wt.exists())
        self.assertEqual("cancelled", self.nxt(run)["stage"])

class MergeGate(Base):
    def test_merge_output_and_time_parsing(self):
        for raw, want in [("2026-12-01T10:00:00Z", "2026-12-01T10:00:00Z"),
                          ("2026-12-01T15:30:00.123+05:30", "2026-12-01T10:00:00Z"),
                          ("2026-12-01T10:00:00.123456789Z", "2026-12-01T10:00:00Z"),
                          ("2026-12-01T05:00:00-0500", "2026-12-01T10:00:00Z"),
                          (None, None), ("", None), ("0001-01-01T00:00:00Z", None),
                          ("0001-01-01T00:00:00+05:30", None),
                          ("2026-12-01T10:00:00", None), ("yesterday", None),
                          ("2026-02-30T10:00:00Z", None), (20261201, None)]:
            self.assertEqual(want, fl.normalise_time(raw), raw)
        gh = {"state": "MERGED", "mergedAt": "2026-12-01T10:00:00Z"}
        for raw, want in [(json.dumps(gh), ("MERGED", "2026-12-01T10:00:00Z")),
                          (json.dumps(gh, indent=2), ("MERGED", "2026-12-01T10:00:00Z")),
                          ("fetching...\n" + json.dumps(gh), ("MERGED", "2026-12-01T10:00:00Z")),
                          ('{"state":"OPEN","mergedAt":null}', ("OPEN", None)),
                          ("MERGED 2026-12-01T10:00:00Z", ("MERGED", "2026-12-01T10:00:00Z")),
                          ("merged\n", ("MERGED", None)),
                          ("checking the host\nstill checking\nOPEN\n\n", ("OPEN", None)),
                          ("", ("UNKNOWN", None)), ("{}", ("UNKNOWN", None)),
                          ('{"state": null}', ("UNKNOWN", None)), ('{"state": 1}', ("UNKNOWN", None))]:
            got = fl.parse_merge_state(raw)
            self.assertEqual(want, (got["state"], got["merged_at"]), raw)

    def to_merge(self):
        run, wt = self.to_build()
        self.commit(wt, "src/B.java", "class B {}\n")
        self.report(run, wt)
        self.f("verify", run)
        self.review_all(run)
        self.f("pr", run)
        self.assertEqual("awaiting_merge", self.nxt(run)["stage"])
        return run, wt

    def fake_host(self, output):
        """A status_command that prints whatever the state file holds and logs each call."""
        d = Path(self.tmp.name)
        self.calls = d / "calls.log"
        (d / "state").write_text(output)
        script = d / "host.py"
        script.write_text("import sys\nfrom pathlib import Path\nd = Path(__file__).parent\n"
                          "with open(d / 'calls.log', 'a') as f:\n    f.write(' '.join(sys.argv[1:]) + '\\n')\n"
                          "print((d / 'state').read_text())\n")
        self.configure(pr={"provider": "none", "status_command": [sys.executable, str(script), "{branch}"]})

    def host_calls(self):
        return self.calls.read_text().splitlines() if self.calls.exists() else []

    def run_obj(self, run):
        return fl.Store(str(self.repo)).run(run)

    def last_event(self, run, kind):
        return [e for e in self.run_obj(run).events() if e["kind"] == kind][-1]

    def test_sync_records_host_time(self):
        run, _ = self.to_merge()
        self.fake_host("OPEN")
        self.assertEqual("", self.f("sync", run).stdout)
        self.assertNotIn("merged", self.run_obj(run).data("pr.json"))
        self.assertEqual(1, len(self.host_calls()))
        self.fake_host('{"state":"MERGED","mergedAt":"2026-12-01T15:30:00+05:30"}')
        self.assertEqual(f"{run}: merged\n", self.f("sync", run).stdout)
        self.assertEqual("2026-12-01T10:00:00Z", self.run_obj(run).data("pr.json")["merged"])
        self.assertEqual("done", self.nxt(run)["stage"])
        self.assertEqual(2, len(self.host_calls()))
        self.assertEqual(self.run_obj(run).meta["branch"], self.host_calls()[-1])
        self.assertIn("merged at 2026-12-01T10:00:00Z", self.last_event(run, "merged")["detail"])
        self.assertEqual("", self.f("sync", run).stdout)
        self.assertEqual(2, len(self.host_calls()), "a merged run is not asked again")

    def test_bare_state_output_still_works_for_sync(self):
        run, _ = self.to_merge()
        self.fake_host("MERGED")
        self.assertEqual(f"{run}: merged\n", self.f("sync", run).stdout)
        self.assertRegex(self.run_obj(run).data("pr.json")["merged"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")
        self.assertIn("gave no merge time", self.last_event(run, "merged")["detail"])
        self.assertEqual(1, len(self.host_calls()))

    def test_open_pr_blocks_merge_approval(self):
        run, _ = self.to_merge()
        self.fake_host("checking\nOPEN")
        gate = self.nxt(run)
        self.assertIn("Approval is refused until the host reports the PR as MERGED", gate["why"])
        art = self.run_obj(run).art
        before = [(art / n).read_bytes() for n in ("approvals.json", "pr.json")]
        out = self.human(gate["approval_command"])
        self.assertIn("block", out)
        self.assertIn("OPEN", out)
        self.assertEqual("awaiting_merge", self.nxt(run)["stage"])
        self.assertEqual(before, [(art / n).read_bytes() for n in ("approvals.json", "pr.json")])
        self.assertEqual(1, len(self.host_calls()))

    def test_merged_pr_approval_records_host_time(self):
        run, _ = self.to_merge()
        self.fake_host("MERGED 2026-12-01T10:00:00Z")
        self.human(self.nxt(run)["approval_command"])
        self.assertEqual("done", self.nxt(run)["stage"])
        r = self.run_obj(run)
        self.assertEqual("2026-12-01T10:00:00Z", r.data("pr.json")["merged"])
        self.assertEqual("awaiting_merge", r.data("approvals.json")[-1]["stage"])
        self.assertEqual(1, len(self.host_calls()))
        kinds = [e["kind"] for e in r.events()]
        self.assertLess(len(kinds) - 1 - kinds[::-1].index("approved"), len(kinds) - 1 - kinds[::-1].index("merged"))
        self.assertTrue(self.last_event(run, "approved")["detail"].startswith("awaiting_merge by human via "))
        self.assertIn("merged at 2026-12-01T10:00:00Z", self.last_event(run, "merged")["detail"])

    def test_github_provider_asks_gh_once(self):
        d = Path(self.tmp.name)
        sh(["git", "init", "-q", "--bare", str(d / "origin.git")], d)
        sh(["git", "remote", "add", "origin", str(d / "origin.git")], self.repo)
        (d / "bin").mkdir()
        gh = d / "bin" / "gh"
        gh.write_text(f"#!{sys.executable}\nimport json, sys\nfrom pathlib import Path\n"
                      f"d = Path({str(d)!r})\n"
                      "with open(d / 'gh.log', 'a') as f:\n    f.write(json.dumps(sys.argv[1:]) + '\\n')\n"
                      "if sys.argv[1:3] == ['pr', 'create']:\n    print('https://github.example/o/r/pull/1')\n"
                      "elif sys.argv[1:3] == ['pr', 'view']:\n    print((d / 'state').read_text())\n")
        gh.chmod(0o755)
        old_path = os.environ.get("PATH", "")
        os.environ["PATH"] = str(d / "bin") + os.pathsep + old_path
        self.addCleanup(os.environ.__setitem__, "PATH", old_path)
        self.configure(pr={"provider": "github"})

        def views():
            calls = [json.loads(line) for line in (d / "gh.log").read_text().splitlines()]
            return [c for c in calls if c[:2] == ["pr", "view"]]

        run, _ = self.to_merge()
        self.assertIn("refused until the host reports the PR as MERGED", self.nxt(run)["why"])
        branch = self.run_obj(run).meta["branch"]
        (d / "state").write_text(json.dumps({"state": "OPEN", "mergedAt": None}, indent=2))
        out = self.human(self.nxt(run)["approval_command"])
        self.assertIn("block", out)
        self.assertIn("OPEN", out)
        self.assertEqual("awaiting_merge", self.nxt(run)["stage"])
        self.assertEqual(1, len(views()))
        (d / "state").write_text('{"state":"MERGED","mergedAt":"2026-12-01T15:30:00+05:30"}')
        self.human(self.nxt(run)["approval_command"])
        self.assertEqual("done", self.nxt(run)["stage"])
        self.assertEqual("2026-12-01T10:00:00Z", self.run_obj(run).data("pr.json")["merged"])
        self.assertEqual([["pr", "view", branch, "--json", "state,mergedAt"]] * 2, views())

    def test_no_host_approval_confirms_merge(self):
        run, _ = self.to_merge()
        gate = self.nxt(run)
        self.assertIn("your approval is the record of the merge", gate["why"])

        self.configure(pr={"provider": "none", "status_command": ["echo", "{oops}"]})
        with self.assertRaises(fl.FactoryError) as e:
            self.run_obj(run).merge_state()
        self.assertIn("pr.status_command", str(e.exception))
        self.assertEqual("awaiting_merge", self.nxt(run)["stage"], "a bad template never breaks factory next")
        self.assertIn("pr.status_command", self.human(gate["approval_command"]))
        self.assertEqual("awaiting_merge", self.nxt(run)["stage"])

        for pr in ({"provider": "manual"}, {"provider": "none"},
                   {"provider": "command", "command": ["echo", "https://pr.example/1"]}):
            self.configure(pr=pr)
            self.assertIsNone(self.run_obj(run).merge_state(), pr)
        self.human(gate["approval_command"])
        self.assertEqual("done", self.nxt(run)["stage"])
        self.assertRegex(self.run_obj(run).data("pr.json")["merged"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")
        self.assertIn("no PR host to ask", self.last_event(run, "merged")["detail"])


class Board(Base):
    def card(self, run):
        c = board.describe(fl.Store(str(self.repo)).run(run))
        return c, {g["key"]: g["state"] for g in c["gates"]}

    def test_cards_follow_the_evidence(self):
        run, wt = self.new()
        c, g = self.card(run)
        self.assertEqual(("discover", "queued"), (c["column"], c["state"]))
        self.discover(run)
        self.spec(run, wt)
        self.plan_review(run)
        c, g = self.card(run)
        self.assertEqual(("approval", "you", "passed", "waiting"),
                         (c["column"], c["state"], g["plan_review"], g["plan_approval"]))
        self.human(self.nxt(run)["approval_command"])
        self.commit(wt, "src/B.java", "class B {}\n")
        self.report(run, wt)
        self.f("verify", run)
        c, g = self.card(run)
        self.assertEqual(("review", "passed", "passed", "pending", "skipped"),
                         (c["column"], g["plan_approval"], g["verify"], g["code"], g["jvm"]))
        self.spec(run, wt, SPEC + "a different spec")
        c, g = self.card(run)
        self.assertEqual(("plan", "pending", "pending", "pending"),
                         (c["column"], g["plan_review"], g["plan_approval"], g["verify"]),
                         "nothing earned by the old spec may still show as passed")

    def test_rejected_review_moves_card_back_and_counts_it(self):
        run, wt = self.to_build()
        self.commit(wt, "src/b.py", "import subprocess\n")
        self.report(run, wt)
        self.f("verify", run)
        self.review_all(run, {"security": BAD})
        c, g = self.card(run)
        self.assertEqual(("build", "failed", 1), (c["column"], g["security"], c["rework"]["fix"]))

    def test_card_carries_size_and_timeline(self):
        run, wt = self.to_build()
        self.commit(wt, "src/B.java", "class B {}\nclass C {}\n")
        self.report(run, wt)
        c, _ = self.card(run)
        self.assertEqual({"files": 1, "added": 2, "removed": 0, "commits": 1}, c["diffstat"])
        cols = [s["column"] for s in c["timeline"]]
        self.assertEqual("discover", cols[0])
        self.assertEqual(c["column"], cols[-1])
        self.assertIn("approval", cols)
        self.assertEqual([{"text": "it works", "status": None, "evidence": None}], c["criteria"])

    def test_running_checks_are_visible_then_cleared(self):
        run, wt = self.to_build()
        marker = fl.Store(str(self.repo)).run(run).dir / "verifying.json"
        self.configure(verify=[f'test -f "{marker.as_posix()}"'])
        self.commit(wt, "src/B.java", "class B {}\n")
        self.report(run, wt)
        self.assertEqual(0, self.f("verify", run).returncode)
        self.assertEqual("passed", self.card(run)[1]["verify"])
        self.assertFalse(marker.exists())

    def test_activity_feed_never_records_command_arguments(self):
        run, wt = self.new()
        ev = {"cwd": str(wt), "hook_event_name": "PostToolUse", "tool_name": "Bash",
              "agent_type": "factory:builder",
              "tool_input": {"command": "TOKEN=hunter2 curl -H 'Authorization: s3cret' http://x"}}
        sh([*HOOK, "track"], wt, json.dumps(ev))
        c, _ = self.card(run)
        self.assertEqual("ran curl", c["doing"]["text"])
        self.assertEqual("working", c["state"])
        self.assertNotIn("hunter2", json.dumps(c))
        self.assertNotIn("s3cret", json.dumps(c))

    def test_describe_includes_lane_and_follow_up(self):
        run, _ = self.new()
        path = self.repo / ".git" / "factory" / "runs" / run / "run.json"

        def routed():
            c, _ = self.card(run)
            return c["lane"], c["follow_up"]

        self.assertEqual(("full", None), routed())
        meta = json.loads(path.read_text())
        del meta["lane"], meta["follow_up"]
        fl.write_json(path, meta)
        self.assertEqual(("full", None), routed())
        fl.write_json(path, {**meta, "lane": "bogus"})
        self.assertEqual("full", routed()[0])
        fl.write_json(path, {**meta, "lane": "quick", "follow_up": "parent-x"})
        self.assertEqual(("quick", "parent-x"), routed())

    def test_reroute_reads_as_a_sentence(self):
        run, _ = self.new()
        r = fl.Store(str(self.repo)).run(run)
        r.set_lane("quick", ["test"])
        r.set_lane("full", ["risk path changed: hooks/x.sh"])
        r.event("rerouted", "garbage")
        r.event("rerouted", "")
        r.event("rerouted", "quick -> full: " + "y" * 400)
        texts = [e["text"] for e in self.card(run)[0]["feed"]]
        for t in ("Moved to the quick lane: test", "Moved to the full lane: risk path changed: hooks/x.sh",
                  "Lane changed: garbage", "Lane changed"):
            self.assertIn(t, texts)
        long = [t for t in texts if "yyyy" in t]
        self.assertEqual(1, len(long), texts)
        self.assertLessEqual(len(long[0]), 230)

    def test_board_ui_shows_route_and_keeps_epic_swimlanes(self):
        js = (ROOT / "lib" / "web" / "app.js").read_text()
        css = (ROOT / "lib" / "web" / "app.css").read_text()

        def block(start, end):
            i = js.index(start)
            j = js.find(end, i + len(start))
            return js[i:j if j >= 0 else len(js)]

        for name in ("Card", "Runs", "Drawer"):
            body = block(f"function {name}(", "\nfunction ")
            self.assertIn("RouteChip", body, name)
            if name != "Card":
                self.assertIn("ParentChip", body, name)
        self.assertIn("inherited:", block("const GATE = {", "};"))
        self.assertIn("inherited:", block("const PATHS = {", "};"))
        clear = next(line for line in block("function Track(", "\nfunction ").splitlines() if "clear = clear &&" in line)
        self.assertIn('"inherited"', clear)
        for kept in ("lanes.map((lane) =>", 'class="lane"', 'group === "epic"'):
            self.assertIn(kept, js)
        for kept in (".lane {", ".lane h3 {", ".chip.route", ".mark.inherited"):
            self.assertIn(kept, css)
        node = shutil.which("node")
        if node:
            p = subprocess.run([node, "--check", str(ROOT / "lib" / "web" / "app.js")], capture_output=True, text=True)
            self.assertEqual(0, p.returncode, p.stderr)


def assistant(mid, inp, out, read=0, write=0, text="ok"):
    """One transcript line as Claude Code writes it: one line per content block, same usage on each."""
    return json.dumps({"type": "assistant", "message": {
        "id": mid, "role": "assistant", "content": [{"type": "text", "text": text}],
        "usage": {"input_tokens": inp, "output_tokens": out,
                  "cache_read_input_tokens": read, "cache_creation_input_tokens": write}}})


class Spend(Base):
    T0 = 1_780_000_000

    def ts(self, offset):
        return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(self.T0 + offset))

    def transcript(self, name, lines):
        p = Path(self.tmp.name) / "transcripts" / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("\n".join(lines) + "\n")
        return p

    def hook(self, wt, kind, agent, agent_id=None, **extra):
        ev = {"cwd": str(wt), "hook_event_name": kind, "agent_type": agent, **extra}
        if agent_id:
            ev["agent_id"] = agent_id
        return sh([*HOOK, "track"], wt, json.dumps(ev))

    def stop(self, wt, agent, agent_id, *lines):
        path = self.transcript(f"{agent_id}-{time.monotonic_ns()}.jsonl", lines)
        return self.hook(wt, "SubagentStop", agent, agent_id, agent_transcript_path=str(path))

    def spend(self, run):
        return board.describe(fl.Store(str(self.repo)).run(run))["spend"]

    def test_subagent_stop_records_token_usage(self):
        run, wt = self.new()
        self.hook(wt, "SubagentStart", "factory:builder", "b1")
        repeated = assistant("msg_1", 10, 100, 1000, 50, text="SECRET-hunter2")
        self.stop(wt, "factory:builder", "b1",
                  json.dumps({"type": "user", "message": {"content": "the usage of SECRET-hunter2"}}),
                  repeated, repeated, repeated,
                  assistant("msg_2", 5, 20, 300, 0),
                  '{"type": "assistant", "message": {"usage": broken')
        sp = self.spend(run)
        self.assertEqual({"input": 15, "output": 120, "cache_read": 1300, "cache_write": 50,
                          "agents": 1, "partial": False}, sp["tokens"])
        raw = (fl.Store(str(self.repo)).run(run).dir / "usage.jsonl").read_text()
        self.assertEqual(1, len(raw.splitlines()))
        rec = json.loads(raw)
        self.assertEqual(("factory:builder", "b1", 2), (rec["agent"], rec["agent_id"], rec["messages"]))
        for text in (raw, json.dumps(board.describe(fl.Store(str(self.repo)).run(run)))):
            self.assertNotIn("hunter2", text)

    def test_usage_transcript_found_from_session_path(self):
        run, wt = self.new()
        session = Path(self.tmp.name) / "project" / "sess-1.jsonl"
        sub = session.parent / "sess-1" / "subagents" / "agent-a77.jsonl"
        sub.parent.mkdir(parents=True)
        sub.write_text(assistant("m", 3, 4, 5, 6) + "\n")
        self.hook(wt, "SubagentStop", "factory:analyst", "a77", transcript_path=str(session))
        self.assertEqual({"input": 3, "output": 4, "cache_read": 5, "cache_write": 6, "agents": 1, "partial": False},
                         self.spend(run)["tokens"])

    def test_missing_transcript_leaves_usage_unrecorded(self):
        run, wt = self.new()
        gone = Path(self.tmp.name) / "nowhere"
        p = self.hook(wt, "SubagentStop", "factory:builder", "b9",
                      agent_transcript_path=str(gone / "agent.jsonl"), transcript_path=str(gone / "s.jsonl"))
        self.assertEqual(0, p.returncode)
        r = fl.Store(str(self.repo)).run(run)
        self.assertIn(("agent_finished", "factory:builder"), [(e["kind"], e["detail"]) for e in r.events()])
        self.assertFalse((r.dir / "usage.jsonl").exists())
        self.assertIsNone(self.spend(run)["tokens"])

    def test_usage_totals_by_role_and_stage(self):
        run, wt = self.new()
        self.hook(wt, "SubagentStart", "factory:mystery", "m1")
        self.stop(wt, "factory:mystery", "m1", assistant("x", 7, 7))
        self.hook(wt, "SubagentStart", "factory:code-reviewer", "c1")
        self.stop(wt, "factory:code-reviewer", "c1", assistant("c", 1, 2, 3, 4))
        self.hook(wt, "SubagentStart", "factory:builder", "b1")
        self.stop(wt, "factory:builder", "b1", assistant("b", 10, 100))
        # Resumed: the same agent reports its cumulative usage again, with no new start.
        self.stop(wt, "factory:builder", "b1", assistant("b", 10, 100), assistant("b2", 20, 200))
        self.hook(wt, "SubagentStart", "factory:builder", "b2")
        self.stop(wt, "factory:builder", "b2", assistant("z", 5, 50, 500, 5))
        sp = self.spend(run)
        self.assertEqual({"input": 43, "output": 359, "cache_read": 503, "cache_write": 9, "agents": 4,
                          "partial": False}, sp["tokens"])
        got = [(r["role"], r["stage"], r["runs"], r["tokens"]) for r in sp["roles"]]
        self.assertEqual([
            ("builder", "build", 2, {"input": 35, "output": 350, "cache_read": 500, "cache_write": 5}),
            ("code-reviewer", "review", 1, {"input": 1, "output": 2, "cache_read": 3, "cache_write": 4}),
            ("mystery", None, 1, {"input": 7, "output": 7, "cache_read": 0, "cache_write": 0}),
        ], got)

    def test_agent_time_unions_overlapping_agents(self):
        run, _ = self.new()
        r = fl.Store(str(self.repo)).run(run)
        script = [(0, "created", ""),
                  (10, "agent_started", "factory:builder"),
                  (110, "agent_started", "factory:builder"),       # restarted: the first attempt ends here
                  (310, "agent_finished", "factory:builder"),
                  (400, "agent_started", "factory:code-reviewer"),
                  (450, "agent_started", "factory:security-reviewer"),
                  (500, "agent_finished", "factory:code-reviewer"),
                  (600, "agent_finished", "factory:security-reviewer"),
                  (650, "agent_finished", "factory:analyst"),      # never started: ignored
                  (700, "agent_started", "factory:planner")]      # still working
        events = [{"ts": self.ts(o), "kind": k, "detail": d} for o, k, d in script]
        (r.dir / "events.jsonl").write_text("".join(json.dumps(e) + "\n" for e in events))
        fl.write_json(r.dir / "heartbeat.json", {"ts": self.ts(1000), "tool": "Read"})
        t = lambda o: self.T0 + o  # noqa: E731
        self.assertEqual([("builder", t(10), t(110)), ("builder", t(110), t(310)),
                          ("code-reviewer", t(400), t(500)), ("security-reviewer", t(450), t(600)),
                          ("planner", t(700), t(1000))],
                         board.agent_intervals(events, self.ts(1000)))
        self.assertEqual([("planner", t(700), t(700))], board.agent_intervals(events[-1:], self.ts(500)))
        sp = self.spend(run)
        self.assertEqual(300 + 200 + 300, sp["agent_seconds"])
        self.assertEqual([("planner", "plan", 1, 300), ("builder", "build", 2, 300),
                          ("code-reviewer", "review", 1, 100), ("security-reviewer", "review", 1, 150)],
                         [(x["role"], x["stage"], x["runs"], x["seconds"]) for x in sp["roles"]])
        self.assertIsNone(sp["tokens"])
        self.assertTrue(all(x["tokens"] is None for x in sp["roles"]))

    def test_killed_agent_ends_at_its_last_activity(self):
        run, _ = self.new()
        r = fl.Store(str(self.repo)).run(run)
        script = [(0, "created", ""),
                  (10, "agent_started", "factory:builder"),            # killed: never finished
                  (200, "agent_started", "factory:code-reviewer"),
                  (400, "agent_finished", "factory:code-reviewer"),
                  (500, "agent_started", "factory:planner"),           # open, no own activity after its start
                  (600, "agent_started", "factory:security-reviewer"),
                  (800, "agent_started", "factory:security-reviewer"), # restart closes the first attempt
                  (900, "agent_finished", "factory:security-reviewer")]
        events = [{"ts": self.ts(o), "kind": k, "detail": d} for o, k, d in script]
        (r.dir / "events.jsonl").write_text("".join(json.dumps(e) + "\n" for e in events))
        fl.write_json(r.dir / "heartbeat.json", {"ts": self.ts(1000), "tool": "Read"})
        act = lambda o, who: json.dumps({"ts": self.ts(o), "who": who, "text": "Read x"})  # noqa: E731
        lines = [act(50, "builder"), act(70, "builder"), act(300, "code-reviewer"), act(450, "planner"),
                 act(620, "security-reviewer"), act(850, "security-reviewer"),
                 json.dumps({"who": "builder", "ts": "bad"}), json.dumps({"who": "builder"}), json.dumps([1]),
                 json.dumps({"who": 5, "ts": self.ts(900)}), "not json {",
                 *[act(950, "orchestrator")] * 45]
        (r.dir / "activity.jsonl").write_text("".join(line + "\n" for line in lines))
        acts = []
        for line in lines:
            with contextlib.suppress(json.JSONDecodeError):
                acts.append(json.loads(line))
        t = lambda o: self.T0 + o  # noqa: E731
        self.assertEqual([("builder", t(10), t(70)), ("code-reviewer", t(200), t(400)),
                          ("planner", t(500), t(1000)), ("security-reviewer", t(600), t(620)),
                          ("security-reviewer", t(800), t(900))],
                         board.agent_intervals(events, self.ts(1000), acts))
        sp = self.spend(run)
        self.assertEqual(760, sp["agent_seconds"])
        self.assertEqual({"builder": 60, "code-reviewer": 200, "planner": 500, "security-reviewer": 120},
                         {x["role"]: x["seconds"] for x in sp["roles"]})

    def test_spend_marks_end_of_finished_runs(self):
        run, _ = self.new()
        r = fl.Store(str(self.repo)).run(run)
        sp = self.spend(run)
        self.assertEqual((r.meta["created"], None, 0), (sp["started"], sp["ended"], sp["agent_seconds"]))
        self.f("cancel", run, "--reason", "not needed")
        r = fl.Store(str(self.repo)).run(run)
        self.assertEqual(r.meta["cancelled"], self.spend(run)["ended"])

    def test_spend_ended_is_merge_time_of_merged_runs(self):
        run, _ = self.new()
        r = fl.Store(str(self.repo)).run(run)
        fl.write_json(r.art / "pr.json", {"url": "https://example.test/pr/1", "number": 1, "sha": r.head(),
                                          "merged": "2026-12-01T10:00:00Z"})
        self.assertEqual("2026-12-01T10:00:00Z", self.spend(run)["ended"])

    def test_overflowing_usage_record_is_skipped(self):
        run, _ = self.new()
        r = fl.Store(str(self.repo)).run(run)
        ts = self.ts(100)
        (r.dir / "usage.jsonl").write_text(
            f'{{"ts": "{ts}", "agent": "factory:builder", "agent_id": "b1", "input": 5, "output": 7}}\n'
            f'{{"ts": "{ts}", "agent": "factory:builder", "agent_id": "b2", "input": 1e400}}\n'
            f'{{"ts": "{ts}", "agent": "factory:builder", "agent_id": "b1", "output": 1e400}}\n')
        d = board.describe(fl.Store(str(self.repo)).run(run))
        self.assertEqual(run, d["id"])
        self.assertEqual({"input": 5, "output": 7, "cache_read": 0, "cache_write": 0, "agents": 1, "partial": False},
                         d["spend"]["tokens"])


class Dashboard(Base):
    @contextlib.contextmanager
    def served(self):
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
        p = subprocess.Popen([*CLI, "dashboard", "--port", str(port)], cwd=self.repo,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            url = f"http://127.0.0.1:{port}"
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            for _ in range(50):
                try:
                    opener.open(url + "/api/state", timeout=5).read()
                    break
                except OSError:
                    time.sleep(0.1)
            yield url, opener
        finally:
            p.kill()
            p.wait()

    def test_stream_pushes_changes(self):
        run, _ = self.new()
        with self.served() as (url, opener), opener.open(url + "/api/stream", timeout=20) as stream:
            def event():
                while True:
                    line = stream.readline().decode()
                    if line.startswith("data: "):
                        return json.loads(line[6:])["repos"][0]["runs"][0]

            self.assertEqual("discover", event()["column"])
            self.discover(run)
            for _ in range(5):
                if event()["column"] == "plan":
                    return
            self.fail("the change was never pushed")

    def test_page_assets_are_local_and_whitelisted(self):
        with self.served() as (url, opener):
            for path in ("/", "/app.js", "/app.css", "/vendor/preact-htm.js", "/fonts/plex-400.woff2"):
                self.assertEqual(200, opener.open(url + path).status, path)
            page = opener.open(url + "/").read().decode()
            self.assertNotIn("http://", page)
            self.assertNotIn("https://", page)
            for path in ("/cli.py", "/vendor/../../cli.py", "/web/app.js"):
                with self.assertRaises(urllib.error.HTTPError):
                    opener.open(url + path)

    def test_serves_state_and_refuses_foreign_hosts(self):
        run, _ = self.new()
        with self.served() as (url, opener):
            state = json.load(opener.open(url + "/api/state"))
            self.assertEqual(run, state["repos"][0]["runs"][0]["id"])
            spend = state["repos"][0]["runs"][0]["spend"]
            self.assertEqual((None, 0), (spend["tokens"], spend["agent_seconds"]))
            self.assertIn("thing", opener.open(f"{url}/api/artifact?repo=0&run={run}&name=intake.md").read().decode())
            for req in (urllib.request.Request(url + "/api/state", headers={"Host": "evil.example"}),
                        urllib.request.Request(f"{url}/api/artifact?run={run}&name=../run.json")):
                with self.assertRaises(urllib.error.HTTPError):
                    opener.open(req)

    def test_review_api_assets_and_board_link(self):
        run, wt = self.new()
        self.discover(run)
        self.spec(run, wt)
        with self.served() as (url, opener):
            data = json.load(opener.open(f"{url}/api/review?repo=0&run={run}"))
            self.assertEqual((run, "x"), (data["run"], data["goal"]))
            port = int(url.rsplit(":", 1)[1])
            self.plan_review(run)
            gate = self.nxt(run)
            self.assertEqual(f"{url}/#open=card:0:{run}&doc=spec.md&mode=review", gate["review_url"])
            self.assertTrue(gate["board_running"])
            self.assertEqual(port, fl.read_json(fl.Store(str(self.repo)).root / "dashboard.json")["port"])
            for path in ("/review.js", "/vendor/mermaid.min.js"):
                self.assertEqual(200, opener.open(url + path).status, path)
            for bad in (f"{url}/api/review?repo=5&run={run}", f"{url}/api/review?repo=0&run=../x"):
                with self.assertRaises(urllib.error.HTTPError):
                    opener.open(bad)


class BaseName(Base):
    def test_plain_base_rules(self):
        for base, remotes, want in [("origin/main", ["origin"], "main"),
                                    ("origin/feature/x", ["origin"], "feature/x"),
                                    ("feature/x", ["origin"], "feature/x"),
                                    ("origin/main", [], "origin/main"),
                                    ("main", ["origin"], "main")]:
            self.assertEqual(want, fl.plain_base(base, remotes), (base, remotes))
        for base, remotes, says in [("origin/x/main", ["origin", "origin/x"], "remote 'origin/x'"),
                                    ("origin/", ["origin", "upstream"], "does not name a branch"),
                                    ("origin/HEAD", ["origin", "upstream"], "does not name a branch"),
                                    ("upstream/", ["origin", "upstream"], "does not name a branch"),
                                    ("upstream/main", ["origin", "upstream"], "remote 'upstream'")]:
            with self.assertRaises(fl.FactoryError, msg=base) as e:
                fl.plain_base(base, remotes)
            self.assertIn(says, str(e.exception))
            self.assertIn(repr(base), str(e.exception))

    def with_origin(self):
        """A bare origin holding main, with local main one commit ahead of it."""
        self.origin = Path(self.tmp.name).resolve() / "origin.git"
        sh(["git", "init", "-q", "--bare", str(self.origin)], self.repo)
        sh(["git", "remote", "add", "origin", str(self.origin)], self.repo)
        sh(["git", "push", "-q", "origin", "main"], self.repo)
        (self.repo / "src" / "Local.java").write_text("class Local {}\n")
        sh(["git", "add", "src/Local.java"], self.repo)
        sh(["git", "commit", "-qm", "local only"], self.repo)

    def rev(self, ref):
        return sh(["git", "rev-parse", ref], self.repo).stdout.strip()

    def meta(self, run):
        return fl.Store(str(self.repo)).run(run).meta

    def new_on(self, *args):
        return json.loads(self.f("new", "--title", "t", *args, stdin="please add a thing").stdout)["run"]

    def test_origin_prefixed_base_is_normalised(self):
        self.with_origin()
        self.assertNotEqual(self.rev("main"), self.rev("origin/main"))
        run = self.new_on("--base", "origin/main")
        meta = self.meta(run)
        self.assertEqual(("main", self.rev("origin/main")), (meta["base"], meta["base_sha"]))
        created = [e for e in fl.Store(str(self.repo)).run(run).events() if e["kind"] == "created"][-1]
        self.assertTrue(created["detail"].startswith(f"branch factory/{run} from main@"), created["detail"])

    def test_origin_prefixed_config_base_is_normalised(self):
        self.with_origin()
        self.configure(base_branch="origin/main")
        meta = self.meta(self.new_on())
        self.assertEqual(("main", self.rev("origin/main")), (meta["base"], meta["base_sha"]))
        self.assertNotEqual(self.rev("main"), meta["base_sha"])

    def test_slashed_branch_is_kept(self):
        # Without any remote, a local slashed branch is used as it is.
        sh(["git", "branch", "feature/y"], self.repo)
        meta = self.meta(self.new_on("--base", "feature/y"))
        self.assertEqual(("feature/y", self.rev("feature/y")), (meta["base"], meta["base_sha"]))
        # With origin, feature/x is a branch name, not a remote-qualified one.
        self.with_origin()
        sh(["git", "checkout", "-q", "-b", "feature/x"], self.repo)
        (self.repo / "src" / "X.java").write_text("class X {}\n")
        sh(["git", "add", "src/X.java"], self.repo)
        sh(["git", "commit", "-qm", "x"], self.repo)
        sh(["git", "push", "-q", "origin", "feature/x"], self.repo)
        sh(["git", "checkout", "-q", "main"], self.repo)
        meta = self.meta(self.new_on("--base", "feature/x"))
        self.assertEqual(("feature/x", self.rev("origin/feature/x")), (meta["base"], meta["base_sha"]))

    def test_bad_remote_base_is_rejected_before_anything_is_created(self):
        self.with_origin()
        sh(["git", "remote", "add", "upstream", str(self.origin)], self.repo)
        for base in ("upstream/main", "origin/HEAD", "origin/"):
            p = self.f("new", "--title", "t", "--base", base, stdin="please add a thing", ok=False)
            self.assertNotEqual(0, p.returncode, base)
            self.assertIn(f"base {base!r}", p.stderr)
        runs = self.repo / ".git" / "factory" / "runs"
        self.assertEqual([], list(runs.iterdir()) if runs.exists() else [])
        wts = self.repo / ".claude" / "worktrees"
        self.assertEqual([], list(wts.glob("factory-*")) if wts.exists() else [])
        self.assertEqual("", sh(["git", "branch", "--list", "factory/*"], self.repo).stdout.strip())


class Routing(Base):
    def test_routing_defaults_are_valid(self):
        self.assertEqual([], fl.check_config(fl.DEFAULT_CONFIG))
        routing = fl.DEFAULT_CONFIG["routing"]
        self.assertEqual({"max_changed_lines", "risk_paths", "dependency_files"}, set(routing["quick_lane"]))
        self.assertEqual({"path_globs", "content_signals"}, set(routing["security_review"]))

    def test_routing_config_rejects_wrong_types(self):
        cases = [
            ({"routing": None}, "routing must be an object"),
            ({"routing": {"quick_lane": []}}, "routing.quick_lane must be an object"),
            ({"routing": {"quick_lane": {"max_changed_lines": 0}}}, "routing.quick_lane.max_changed_lines"),
            ({"routing": {"quick_lane": {"max_changed_lines": True}}}, "routing.quick_lane.max_changed_lines"),
            ({"routing": {"quick_lane": {"max_changed_lines": "5"}}}, "routing.quick_lane.max_changed_lines"),
            ({"routing": {"quick_lane": {"risk_paths": "hooks/"}}}, "routing.quick_lane.risk_paths"),
            ({"routing": {"quick_lane": {"dependency_files": [""]}}}, "routing.quick_lane.dependency_files"),
            ({"routing": {"security_review": {"path_globs": [1]}}}, "routing.security_review.path_globs"),
            ({"routing": {"security_review": {"content_signals": "x"}}}, "routing.security_review.content_signals"),
            ({"routing": {"security_review": {"content_signals": ["("]}}}, "routing.security_review.content_signals"),
        ]
        for over, says in cases:
            problems = fl.check_config(fl.merge(fl.DEFAULT_CONFIG, over))
            self.assertEqual(1, len(problems), (over, problems))
            self.assertIn(says, problems[0], over)
        bad_regex = fl.check_config(fl.merge(fl.DEFAULT_CONFIG,
                                             {"routing": {"security_review": {"content_signals": ["("]}}}))
        self.assertIn("'('", bad_regex[0])
        self.assertIn("invalid regular expression", bad_regex[0])


    # Sample added lines that must call for the security review, by category and language. The
    # "existing" groups cover the patterns that predate the Python and Kotlin additions.
    SECURITY_SAMPLES = {
        ("process and code loading", "existing"): [
            "import subprocess", 'os.system("ls")', "Popen(args)", 'ProcessBuilder("ls")',
            'Runtime.getRuntime().exec("ls")', "run(cmd, shell=True)", 'execSync("ls")',
        ],
        ("process and code loading", "python"): [
            'os.popen("ls")', 'os.execvp("ls", ["ls"])', 'os.spawnl(os.P_WAIT, "/bin/ls")',
            'await asyncio.create_subprocess_exec("ls")', 'pty.spawn("/bin/sh")', "m = __import__(name)",
            "importlib.import_module(name)", "importlib.util.spec_from_file_location(n, p)",
            'code = compile(src, "f", "exec")',
        ],
        ("process and code loading", "kotlin"): [
            "Class.forName(name)", 'ScriptEngineManager().getEngineByName("js")', "URLClassLoader(arrayOf(url))",
        ],
        ("file I/O", "existing"): [
            'open("x")', "p.read_text()", "Files.readAllBytes(p)", "FileInputStream(f)", "fs.readFileSync(p)",
        ],
        ("file I/O", "python"): [
            "shutil.rmtree(d)", "os.remove(p)", "os.rename(a, b)", "os.makedirs(d)", "os.mkdir(d)",
            "Path(p).unlink()", "os.chmod(p, 0o777)", "zipfile.ZipFile(p).extractall(d)", "d = tempfile.mkdtemp()",
            "fd, p = tempfile.mkstemp()",
        ],
        ("file I/O", "kotlin"): [
            "File(p).readText()", "File(p).writeText(s)", "file.readLines()", "file.appendBytes(b)",
            "file.bufferedReader().use { }", "file.inputStream().use { }", "file.forEachLine { }",
            "dir.deleteRecursively()", "FileReader(f)", 'RandomAccessFile(f, "rw")', "dir.mkdirs()",
            'File.createTempFile("a", "b")', 'val d = createTempDirectory("x")',
        ],
        ("network I/O", "existing"): [
            "urllib.request.urlopen(u)", "requests.get(u)", "import http.client", "import socket", "fetch(u)",
            "HttpClient()", "URLConnection",
        ],
        ("network I/O", "python"): [
            "urlopen(u).read()", "httpx.AsyncClient()", "aiohttp.ClientSession()", "import urllib3",
            "smtplib.SMTP(host)", "paramiko.SSHClient()", "from http.server import HTTPServer",
            "import socketserver", "websockets.connect(u)", "await asyncio.open_connection(h, p)",
            "grpc.insecure_channel(t)", "s = ssl.wrap_socket(sock)", "ctx = ssl.create_default_context()",
            "ctx.wrap_socket(sock)",
        ],
        ("network I/O", "kotlin"): [
            "URL(u).openConnection() as HttpURLConnection", "Socket(host, port)", "ServerSocket(8080)",
            "SocketChannel.open()", "OkHttpClient()", "Retrofit.Builder()", "RestTemplate()", "WebClient.create()",
            "import io.grpc.ManagedChannelBuilder",
        ],
        ("web handlers", "python"): [
            '@app.route("/upload", methods=["POST"])', '@app.post("/items")', '@router.get("/items/{id}")',
            "data = request.get_json()", 'name = request.args["n"]', 'f = request.files["f"]',
            'q = request.GET["q"]', "body = await request.json()", 'urlpatterns = [path("x/", view)]',
        ],
        ("web handlers", "kotlin"): [
            '@PostMapping("/upload")', '@GetMapping("/items/{id}")', '@RequestMapping("/api")',
            "fun upload(@RequestBody body: Upload) = repo.save(body)",
            "fun item(@PathVariable id: Long) = repo.find(id)", "@RestController", '@GET("users/{id}")',
            "val body = call.receive<Upload>()", 'val id = call.parameters["id"]',
            "embeddedServer(Netty, port = 8080) {", "routing {",
        ],
        ("hooks", "existing"): ['{"hookSpecificOutput": {}}', "PreToolUse"],
        ("input parsing", "existing"): [
            "json.loads(s)", "pickle.loads(b)", "yaml.unsafe_load(s)", "eval(s)", "JSON.parse(s)",
            "ObjectMapper()", "deserialize(b)",
        ],
        ("input parsing", "python"): [
            "marshal.loads(b)", "torch.load(p)", "joblib.load(p)", "pd.read_pickle(p)",
            "arr = np.load(p, allow_pickle=True)", "yaml.full_load(s)", "yaml.load_all(s, Loader=yaml.Loader)",
            "yaml.load(s)", "import xml.etree.ElementTree as ET", "ET.fromstring(s)", "from lxml import etree",
        ],
        ("input parsing", "kotlin"): [
            "ObjectInputStream(input).readObject()", "Json.decodeFromString<User>(s)",
            "gson.fromJson(s, User::class.java)", "mapper.readValue<User>(s)", "jacksonObjectMapper()",
            "Yaml().load<Map<String, Any>>(s)", "DocumentBuilderFactory.newInstance()",
        ],
    }

    INNOCUOUS_LINES = [
        "class B {}", "  int x;", "line 1", "x = 1", "echo hi", "on: push", "module x", "require y v1.0.0",
        '{"dependencies": {"left-pad": "1.0.0"}}', "cfg = yaml.safe_load(s)", "# a comment about nothing",
        "def total(items): return sum(i.price for i in items)", "data class User(val name: String, val age: Int)",
        'fun greet(name: String) = "Hello, $name"', 's = name.replace("a", "b")', "path = Path(base) / name",
        "val f = File(dir, name)", 'v = importlib.metadata.version("x")', "val list = mutableListOf<Int>()",
        'logger.info("starting")', 'v = d.get("k")', "cache.post_process()", "@functools.lru_cache(maxsize=None)",
        '@pytest.mark.parametrize("x", [1, 2])', "@property", "@dataclass", "@Test fun works() {}",
        '@Deprecated("old")', 'rx = re.compile(r"[0-9]+")', "def compile(self):",
        "with tempfile.TemporaryDirectory() as d:", "self.request_id = rid", "val routes = listOf(a)",
        "val r = call.execute()",
    ]

    def test_default_security_signals_match_python_and_kotlin(self):
        patterns = fl.DEFAULT_CONFIG["routing"]["security_review"]["content_signals"]
        samples = [line for lines in self.SECURITY_SAMPLES.values() for line in lines]
        for (category, language), lines in self.SECURITY_SAMPLES.items():
            for line in lines:
                with self.subTest(category=category, language=language, line=line):
                    self.assertTrue(any(re.search(p, line) for p in patterns), line)
        for p in patterns:
            with self.subTest(pattern=p):
                self.assertTrue(any(re.search(p, line) for line in samples), f"no sample matches {p}")

    def test_default_security_signals_ignore_innocuous_lines(self):
        patterns = fl.DEFAULT_CONFIG["routing"]["security_review"]["content_signals"]
        for line in self.INNOCUOUS_LINES:
            with self.subTest(line=line):
                self.assertEqual([], [p for p in patterns if re.search(p, line)], line)


    def test_invalid_routing_config_is_explained(self):
        self.configure(routing={"quick_lane": {"max_changed_lines": True}})
        p = self.f("new", "--title", "x", stdin="y", ok=False)
        self.assertNotEqual(0, p.returncode)
        self.assertIn("routing.quick_lane.max_changed_lines", p.stderr)

    def store(self):
        return fl.Store(str(self.repo))

    def test_new_run_has_full_lane_and_no_follow_up(self):
        run, _ = self.new()
        meta = json.loads((self.repo / ".git" / "factory" / "runs" / run / "run.json").read_text())
        self.assertEqual("full", meta["lane"])
        self.assertIn("follow_up", meta)
        self.assertIsNone(meta["follow_up"])

    def test_old_run_without_lane_reads_full(self):
        run, _ = self.new()
        path = self.repo / ".git" / "factory" / "runs" / run / "run.json"
        meta = json.loads(path.read_text())
        del meta["lane"], meta["follow_up"]
        fl.write_json(path, meta)
        r = self.store().run(run)
        self.assertEqual("full", r.lane)
        self.assertIsNone(r.follow_up)
        s = json.loads(json.dumps(r.summary()))
        self.assertEqual("full", s["lane"])
        self.assertIsNone(s["follow_up"])

    def test_set_lane_records_rerouted_event(self):
        run, _ = self.new()
        r = self.store().run(run)
        self.assertTrue(r.set_lane("quick", ["small"]))
        self.assertEqual("quick", self.store().run(run).meta["lane"])
        self.assertEqual("quick", r.lane)
        last = r.events()[-1]
        self.assertEqual("rerouted", last["kind"])
        self.assertIn("full -> quick: small", last["detail"])
        count = len(r.events())
        self.assertFalse(r.set_lane("quick", ["small"]))
        self.assertEqual(count, len(r.events()))
        for lane, reasons in (("fast", ["x"]), ("full", []), ("full", "why"), ("full", [1])):
            with self.assertRaises(fl.FactoryError, msg=(lane, reasons)):
                r.set_lane(lane, reasons)
        self.assertEqual("quick", self.store().run(run).lane)
        self.assertEqual(count, len(r.events()))

    def test_create_run_rejects_bad_lane_and_unknown_follow_up(self):
        store = self.store()
        with self.assertRaises(fl.FactoryError) as e:
            store.create_run("t", "please add a thing", fetch=False, lane="fast")
        self.assertIn("lane must be full or quick", str(e.exception))
        with self.assertRaises(fl.FactoryError) as e:
            store.create_run("t", "please add a thing", fetch=False, follow_up="nope")
        self.assertIn("unknown run: nope", str(e.exception))
        runs = self.repo / ".git" / "factory" / "runs"
        self.assertEqual([], list(runs.iterdir()) if runs.exists() else [])
        wts = self.repo / ".claude" / "worktrees"
        self.assertEqual([], list(wts.glob("factory-*")) if wts.exists() else [])
        # A follow-up of a done run is recorded.
        first, _ = FollowUp.done_run(self)
        r = store.create_run("t", "please add a thing", fetch=False, follow_up=first)
        self.assertEqual((first, "full"), (r.follow_up, r.lane))
        self.assertEqual("quick", store.create_run("q", QUICK_INTAKE, fetch=False, lane="quick").lane)

    def quick(self, run):
        return self.store().run(run).quick_lane()

    def lines(self, n):
        return numbered_lines(n)

    def main_commit(self, path, body):
        (self.repo / path).parent.mkdir(parents=True, exist_ok=True)
        (self.repo / path).write_text(body)
        sh(["git", "add", "-A"], self.repo)
        sh(["git", "commit", "-qm", path], self.repo)

    def test_parse_numstat(self):
        out = "3\t1\tsrc/A.java\0-\t-\tlogo.bin\0" "0\t2\tweird\tname .txt\0"
        self.assertEqual([(3, 1, "src/A.java"), (None, None, "logo.bin"), (0, 2, "weird\tname .txt")],
                         fl.parse_numstat(out))
        self.assertEqual([], fl.parse_numstat(""))

    def test_added_lines_parses_hunks(self):
        diff = ("diff --git a/x b/x\n"
                "index 1111111..2222222 100644\n"
                "--- a/x\n"
                "+++ b/x\n"
                "@@ -1 +1,2 @@\n"
                "-open(x)\n"
                "+kept = 1\n"
                "++ subprocess\n"
                "+++ os.system(cmd)\n"
                "diff --git a/y b/y\n"
                "new file mode 100644\n"
                "--- /dev/null\n"
                "+++ b/y\n"
                "@@ -0,0 +1 @@\n"
                "+second file\n")
        self.assertEqual("kept = 1\n+ subprocess\n++ os.system(cmd)\nsecond file", fl.added_lines(diff))
        self.assertEqual("", fl.added_lines(""))
        # Only "\n" ends a diff line: a lone CR, form feed or Unicode line break stays inside it.
        odd = ("diff --git a/z b/z\n"
               "@@ -0,0 +1,2 @@\n"
               "+x = 1\rimport subprocess\rsubprocess.run(c)\r\n"
               "+import os;\x0cos.system(c)\x0b\x1c\x85  tail\n")
        self.assertEqual("x = 1\rimport subprocess\rsubprocess.run(c)\r\n"
                         "import os;\x0cos.system(c)\x0b\x1c\x85  tail", fl.added_lines(odd))

    def test_quick_lane_eligible_small_change(self):
        run, wt = self.new()
        self.assertEqual({"eligible": True, "reasons": [], "changed_lines": 0, "max_changed_lines": 60},
                         self.quick(run))
        self.commit(wt, "src/B.java", "class B {\n  int x;\n}\n")
        self.assertEqual({"eligible": True, "reasons": [], "changed_lines": 3, "max_changed_lines": 60},
                         self.quick(run))

    def test_quick_lane_too_many_lines(self):
        self.configure(routing={"quick_lane": {"max_changed_lines": 5}})
        run, wt = self.new("too big")
        self.commit(wt, "src/B.java", self.lines(6))
        q = self.quick(run)
        self.assertFalse(q["eligible"])
        self.assertEqual((6, 5), (q["changed_lines"], q["max_changed_lines"]))
        self.assertEqual(1, len(q["reasons"]), q)
        self.assertIn("6 changed lines", q["reasons"][0])
        self.assertIn("limit of 5", q["reasons"][0])
        run, wt = self.new("just fits")
        self.commit(wt, "src/B.java", self.lines(5))
        q = self.quick(run)
        self.assertEqual((True, [], 5), (q["eligible"], q["reasons"], q["changed_lines"]))

    def test_quick_lane_risk_path(self):
        run, wt = self.new()
        self.commit(wt, ".github/workflows/ci.yml", "on: push\n")
        self.commit(wt, "services/api/auth/Login.java", "class Login {}\n")
        q = self.quick(run)
        self.assertFalse(q["eligible"])
        self.assertEqual(sorted(["risk path changed: .github/workflows/ci.yml",
                                 "risk path changed: services/api/auth/Login.java"]), sorted(q["reasons"]))

    def test_quick_lane_new_dependency(self):
        run, wt = self.new("nested dependency")
        self.commit(wt, "web/package.json", '{"dependencies": {"left-pad": "1.0.0"}}\n')
        q = self.quick(run)
        self.assertFalse(q["eligible"])
        self.assertEqual(["new dependency: lines added to web/package.json"], q["reasons"])
        self.main_commit("requirements.txt", self.lines(4))
        run, wt = self.new("drop dependency")
        sh(["git", "rm", "-q", "requirements.txt"], wt)
        sh(["git", "commit", "-qm", "drop"], wt)
        q = self.quick(run)
        self.assertEqual({"eligible": True, "reasons": [], "changed_lines": 4, "max_changed_lines": 60}, q)

    def test_quick_lane_reports_each_limit_separately(self):
        self.configure(routing={"quick_lane": {"max_changed_lines": 2}})
        run, wt = self.new()
        self.commit(wt, "hooks/x.sh", "echo hi\n")
        self.commit(wt, "go.mod", "module x\n\nrequire y v1.0.0\n")
        q = self.quick(run)
        self.assertFalse(q["eligible"])
        self.assertEqual(3, len(q["reasons"]), q)
        self.assertEqual(1, sum("4 changed lines, over the limit of 2" in r for r in q["reasons"]), q)
        self.assertIn("risk path changed: hooks/x.sh", q["reasons"])
        self.assertIn("new dependency: lines added to go.mod", q["reasons"])

    def test_quick_lane_rename_and_binary(self):
        self.main_commit("hooks/a.sh", "echo a\n")
        run, wt = self.new()
        sh(["git", "mv", "hooks/a.sh", "src/a.sh"], wt)
        sh(["git", "commit", "-qm", "move"], wt)
        q = self.quick(run)
        self.assertEqual(["risk path changed: hooks/a.sh"], q["reasons"])
        before = q["changed_lines"]
        (wt / "src" / "logo.bin").write_bytes(b"\x89PNG\x00\x00\x01\xff" * 64)
        sh(["git", "add", "-A"], wt)
        sh(["git", "commit", "-qm", "logo"], wt)
        q = self.quick(run)
        self.assertEqual(before, q["changed_lines"])
        self.assertEqual(["risk path changed: hooks/a.sh"], q["reasons"])

    def test_quick_lane_binary_dependency_file_counts_as_new(self):
        run, wt = self.new()
        (wt / "go.sum").write_bytes(b"\x00\x01binary")
        sh(["git", "add", "-A"], wt)
        sh(["git", "commit", "-qm", "bin"], wt)
        q = self.quick(run)
        self.assertEqual((0, ["new dependency: lines added to go.sum"]), (q["changed_lines"], q["reasons"]))

    def test_quick_lane_ignores_plan_and_reports(self):
        planned, wt = self.to_build("planned")
        self.commit(wt, "hooks/x.sh", "echo hi\n")
        bare, bare_wt = self.new("unplanned")
        self.commit(bare_wt, "hooks/x.sh", "echo hi\n")
        self.assertEqual(self.quick(bare), self.quick(planned))
        self.report(planned, wt)
        art = self.repo / ".git" / "factory" / "runs" / planned / "artifacts"
        fl.write_json(art / "plan.json", {**PLAN, "touched_paths": ["hooks/"], "needs_jvm_review": True})
        q = self.quick(planned)
        self.assertEqual(self.quick(bare), q)
        self.assertEqual(["risk path changed: hooks/x.sh"], q["reasons"])

    def test_triage_shows_quick_lane(self):
        run, wt = self.new()
        self.commit(wt, "src/B.java", "class B {}\n")
        t = json.loads(self.f("triage", run).stdout)
        self.assertEqual({"required", "jvm_reasons", "security_reasons", "files", "outside_plan", "quick_lane"}, set(t))
        self.assertEqual((True, []), (t["quick_lane"]["eligible"], t["quick_lane"]["reasons"]))
        self.assertEqual(["src/B.java"], t["files"])

    def test_next_output_has_no_routing_data(self):
        run, wt = self.to_build()
        self.commit(wt, "src/B.java", "class B {}\n")
        self.report(run, wt)
        self.f("verify", run)
        out = self.f("next", run).stdout
        n = json.loads(out)
        self.assertEqual("review", n["stage"], n)
        for text in (out, n.get("prompt", "")):
            self.assertNotIn("quick_lane", text)
            self.assertNotIn('"lane"', text)
            self.assertNotIn('\\"lane\\"', text)
            self.assertNotIn("follow_up", text)
        self.assertEqual({"required", "jvm_reasons", "security_reasons", "files", "outside_plan"}, set(n["triage"]))

    def triage(self, run):
        return json.loads(self.f("triage", run).stdout)

    def test_security_skipped_without_signals(self):
        run, wt = self.new()
        self.commit(wt, "src/B.java", "class B {}\n")
        t = self.triage(run)
        self.assertEqual((["code"], []), (t["required"], t["security_reasons"]))

    def test_security_required_by_content_signals(self):
        for body in ("import subprocess", 'open("x")', "urllib.request.urlopen(u)", "PreToolUse", "json.loads(s)"):
            with self.subTest(body=body):
                run, wt = self.new(f"signal {body}")
                self.commit(wt, "src/b.py", body + "\n")
                t = self.triage(run)
                self.assertIn("security", t["required"], t)
                self.assertTrue(any(r.startswith("added lines match security signals: ")
                                    for r in t["security_reasons"]), t)

    def test_security_required_by_path(self):
        run, wt = self.new("default path")
        self.commit(wt, "hooks/x.sh", "echo hi\n")
        t = self.triage(run)
        self.assertEqual(["code", "security"], t["required"])
        self.assertEqual(["security path changed: hooks/x.sh"], t["security_reasons"])
        self.main_commit("auth/t.txt", "x\n")
        run, wt = self.new("renamed out")
        sh(["git", "mv", "auth/t.txt", "src/t.txt"], wt)
        sh(["git", "commit", "-qm", "move"], wt)
        t = self.triage(run)
        self.assertIn("security", t["required"], t)
        self.assertIn("security path changed: auth/t.txt", t["security_reasons"])
        self.configure(routing={"security_review": {"path_globs": ["payments/"]}})
        run, wt = self.new("override")
        self.commit(wt, "payments/p.txt", "x\n")
        t = self.triage(run)
        self.assertEqual(["code", "security"], t["required"])
        self.assertEqual(["security path changed: payments/p.txt"], t["security_reasons"])
        run, wt = self.new("override skips default path")
        self.commit(wt, "hooks/x.sh", "echo hi\n")
        t = self.triage(run)
        self.assertEqual((["code"], []), (t["required"], t["security_reasons"]))

    def test_security_path_match_ignores_case(self):
        run, wt = self.new("case")
        self.commit(wt, ".CLAUDE/settings.json", "{}\n")
        t = self.triage(run)
        self.assertEqual(["code", "security"], t["required"], t)
        self.assertEqual(["security path changed: .CLAUDE/settings.json"], t["security_reasons"])

    def test_security_content_cannot_be_hidden(self):
        """Line breaks git does not split on, binary attributes and textconv drivers do not hide added lines."""
        sh(["git", "config", "diff.hide.textconv", "sed -e d"], self.repo)
        cases = [
            ("lone CR", [("src/b.py", b'x = 1\rimport subprocess\rsubprocess.run(["echo", "hi"])\r')]),
            ("form feed", [("src/b.py", b'import os;\x0cos.system("echo ff")\n')]),
            ("-diff attribute", [(".gitattributes", b"* -diff\n"), ("src/b.py", b"import subprocess\n")]),
            ("binary attribute", [(".gitattributes", b"*.py binary\n"), ("src/b.py", b"import subprocess\n")]),
            ("textconv driver", [(".gitattributes", b"*.py diff=hide\n"), ("src/b.py", b"import subprocess\n")]),
        ]
        for name, files in cases:
            with self.subTest(name):
                run, wt = self.new(name)
                for path, body in files:
                    (wt / path).parent.mkdir(parents=True, exist_ok=True)
                    (wt / path).write_bytes(body)
                sh(["git", "add", "-A"], wt)
                sh(["git", "commit", "-qm", name], wt)
                t = self.triage(run)
                self.assertEqual(["code", "security"], t["required"], t)
                self.assertTrue(t["security_reasons"][0].startswith("added lines match security signals: "), t)

    def test_security_ignores_deleted_lines(self):
        self.main_commit("src/old.py", "import subprocess\n")
        run, wt = self.new()
        sh(["git", "rm", "-q", "src/old.py"], wt)
        sh(["git", "commit", "-qm", "drop"], wt)
        t = self.triage(run)
        self.assertEqual((["code"], []), (t["required"], t["security_reasons"]))

    def test_security_and_jvm_are_independent(self):
        safe = ("src/B.java", "class B {}\n")
        risky = ("src/b.py", "import subprocess\n")
        hot = ("src/Hot.java", "class Hot { synchronized void onTick() {} }\n")
        cases = [("neither", [safe], ["code"]), ("security only", [risky], ["code", "security"]),
                 ("jvm only", [hot], ["code", "jvm"]), ("both", [risky, hot], ["code", "security", "jvm"])]
        for name, files, required in cases:
            with self.subTest(name):
                run, wt = self.new(name)
                for path, body in files:
                    self.commit(wt, path, body)
                t = self.triage(run)
                self.assertEqual(required, t["required"], t)
                self.assertEqual("security" in required, bool(t["security_reasons"]), t)
                self.assertEqual("jvm" in required, bool(t["jvm_reasons"]), t)

    def test_security_required_by_python_and_kotlin_signals(self):
        run, wt = self.new("python popen")
        self.commit(wt, "src/b.py", 'os.popen("ls")\n')
        t = self.triage(run)
        self.assertEqual(["code", "security"], t["required"], t)
        self.assertTrue(t["security_reasons"][0].startswith("added lines match security signals: "), t)
        kotlin = [
            ("kotlin file read", "src/B.kt", "val text = File(p).readText()\n"),
            ("spring handler", "src/Api.kt",
             '@PostMapping("/upload")\nfun upload(@RequestBody body: Upload) = repo.save(body)\n'),
        ]
        for name, path, body in kotlin:
            with self.subTest(name):
                run, wt = self.new(name)
                self.commit(wt, path, body)
                t = self.triage(run)
                self.assertEqual(["code", "security"], t["required"], t)
                self.assertEqual([], t["jvm_reasons"], t)
        run, wt = self.new("flask handler")
        self.commit(wt, "src/app.py",
                    '@app.route("/upload", methods=["POST"])\ndef upload():\n    return request.get_json()\n')
        t = self.triage(run)
        self.assertEqual(["code", "security"], t["required"], t)
        self.configure(routing={"security_review": {"content_signals": [r"\bnever_matches\b"]}})
        run, wt = self.new("override")
        self.commit(wt, "src/b.py", 'os.popen("ls")\n')
        t = self.triage(run)
        self.assertEqual((["code"], []), (t["required"], t["security_reasons"]))

    def test_pr_body_and_board_explain_skipped_security(self):
        run, wt = self.to_build()
        self.commit(wt, "src/B.java", "class B {}\n")
        self.report(run, wt)
        self.f("verify", run)
        c = board.describe(self.store().run(run))
        g = {x["key"]: (x["state"], x["note"]) for x in c["gates"]}
        self.assertEqual(("skipped", "Not needed: no security signals in the diff"), g["security"])
        self.assertEqual(("skipped", "Not needed: no performance signals in the diff"), g["jvm"])
        self.assertEqual("pending", g["code"][0])
        self.assertEqual(["factory:code-reviewer"], self.nxt(run)["agents"])
        self.review_all(run)
        self.assertEqual("pr", self.nxt(run)["stage"])
        self.f("pr", run)
        body = self.f("show", run, "pr-body").stdout.splitlines()
        self.assertIn("- security review: skipped, no security signals in the diff (no security paths changed, "
                      "no added lines match subprocess, file or network I/O, hook or input-parsing signals)", body)
        self.assertIn("- jvm review: skipped, no performance signals in the diff", body)
        self.assertFalse(any("security review: **" in line for line in body), body)

    def test_pr_body_shows_unrequired_security_review_instead_of_skipped(self):
        run, wt = self.to_build()
        self.commit(wt, "src/B.java", "class B {}\n")
        self.report(run, wt)
        self.f("verify", run)
        n = self.nxt(run)
        self.assertEqual(["factory:code-reviewer"], n["agents"])
        self.f("review", run, "security", n["sha"], stdin=json.dumps(verdict_for("security", OK)))
        self.review_all(run)
        self.f("pr", run)
        body = self.f("show", run, "pr-body").stdout
        self.assertIn("security review: **approve**", body)
        self.assertNotIn("security review: skipped", body)

    def test_summary_exposes_lane_and_quick_lane(self):
        run, wt = self.new()
        s = self.store().run(run).summary()
        self.assertEqual(("full", None, None), (s["lane"], s["follow_up"], s["quick_lane"]))
        self.commit(wt, "hooks/x.sh", "echo hi\n")
        s = self.store().run(run).summary()
        self.assertEqual("full", s["lane"])
        self.assertEqual({"eligible": False, "reasons": ["risk path changed: hooks/x.sh"],
                          "changed_lines": 1, "max_changed_lines": 60}, s["quick_lane"])


class QuickLane(Base):
    PLAN_STAGES = {"discovery", "awaiting_input", "spec", "plan_review", "awaiting_plan_approval", "plan_stuck"}

    def store(self):
        return fl.Store(str(self.repo))

    def new_quick(self, title="quick thing", intake=QUICK_INTAKE):
        d = json.loads(self.f("new", "--title", title, "--quick", stdin=intake).stdout)
        return d["run"], Path(d["worktree"])

    def run_dir(self, run):
        return self.repo / ".git" / "factory" / "runs" / run

    def meta(self, run):
        return json.loads((self.run_dir(run) / "run.json").read_text())

    def events(self, run, kind):
        return [e for e in self.store().run(run).events() if e["kind"] == kind]

    def lines(self, n):
        return numbered_lines(n)

    def test_quick_intake_criteria_parsing(self):
        text = ("Make it better.\n\n"
                "### ACCEPTANCE CRITERIA:\n"
                "- dash item\n"
                "* star item\n"
                "+ plus item\n"
                "1. numbered dot\n"
                "2) numbered paren\n"
                "- wrapped item\n"
                "  that continues here\n"
                "    and here\n"
                "-   \n"
                "## Notes\n"
                "- not a criterion\n")
        self.assertEqual(["dash item", "star item", "plus item", "numbered dot", "numbered paren",
                          "wrapped item that continues here and here"], fl.intake_criteria(text))
        self.assertEqual([], fl.intake_criteria("just words\n- a bullet\n"))
        self.assertEqual(["x"], fl.intake_criteria("# Acceptance Criteria\n- x\n# Acceptance criteria\n- y\n"))
        self.assertEqual(QUICK_CRITERIA, fl.check_quick_intake(QUICK_INTAKE))

    def test_new_quick_rejects_vague_requests(self):
        many = "Do many things.\n\n## Acceptance criteria\n" + "".join(f"- thing {i}\n" for i in range(16))
        cases = [
            ("empty", "", ["request is empty"]),
            ("one line", "please add a thing", ["Acceptance criteria"]),
            ("description only", "Add a greeting helper.\nIt says hello.\n", ["Acceptance criteria"]),
            ("heading without bullets", "Add it.\n\n## Acceptance criteria\nit works\n", ["Acceptance criteria"]),
            ("criteria only", "## Acceptance criteria\n- it works\n", ["description"]),
            ("headings only", "# Title\n## Acceptance criteria\n", ["description", "Acceptance criteria"]),
            ("16 bullets", many, ["16", "split"]),
        ]
        for name, intake, words in cases:
            with self.subTest(name):
                p = self.f("new", "--title", name, "--quick", stdin=intake, ok=False)
                self.assertNotEqual(0, p.returncode)
                for w in words:
                    self.assertIn(w, p.stderr)
                runs = self.repo / ".git" / "factory" / "runs"
                self.assertEqual([], list(runs.iterdir()) if runs.exists() else [])
                wts = self.repo / ".claude" / "worktrees"
                self.assertEqual([], list(wts.glob("factory-*")) if wts.exists() else [])
                self.assertEqual("", sh(["git", "branch", "--list", "factory/*"], self.repo).stdout.strip())
        with self.assertRaises(fl.FactoryError):
            self.store().create_run("t", "please add a thing", fetch=False, lane="quick")
        self.assertEqual("full", self.store().create_run("t", "please add a thing", fetch=False).lane)

    def test_new_quick_in_help(self):
        self.assertIn("--quick", self.f("new", "--help").stdout)
        run, _ = self.new_quick()
        self.assertEqual("quick", self.meta(run)["lane"])
        self.assertEqual("full", self.meta(self.new()[0])["lane"])

    def test_no_suppressed_options(self):
        self.assertFalse("SUPPRESS" in (ROOT / "lib" / "cli.py").read_text(), "lib/cli.py hides an option")

    def build_json(self, run):
        return json.loads((self.run_dir(run) / "artifacts" / "build.json").read_text())

    def code_review(self, run, sha, verdict=OK):
        return self.f("review", run, "code", sha, stdin=json.dumps(verdict_for("code", verdict, len(QUICK_CRITERIA))))

    def test_quick_build_json_binds_to_intake(self):
        run, wt = self.new_quick()
        self.commit(wt, "src/greet.txt", "hello\n")
        self.report(run, wt)
        first = self.build_json(run)
        self.assertTrue(first["key"].startswith("intake-"), first)
        self.assertIsNone(first["spec_hash"])
        self.commit(wt, "src/greet.txt", "hello there\n")
        self.report(run, wt)
        second = self.build_json(run)
        self.assertEqual(first["key"], second["key"])
        self.assertNotEqual(first["sha"], second["sha"])
        self.assertEqual(first["key"], self.store().run(run).build_key())

    def test_full_run_build_json_keeps_spec_hash(self):
        run, wt = self.to_build()
        self.commit(wt, "src/B.java", "class B {}\n")
        self.report(run, wt)
        b = self.build_json(run)
        spec_hash = self.store().run(run).spec_hash()
        self.assertEqual((spec_hash, spec_hash), (b["key"], b["spec_hash"]))
        self.assertEqual("verify", self.nxt(run)["stage"])
        del b["key"]
        fl.write_json(self.run_dir(run) / "artifacts" / "build.json", b)
        self.assertEqual("verify", self.nxt(run)["stage"], "a build.json from before the key still counts")

    def test_quick_run_starts_at_build(self):
        run, _ = self.new_quick()
        n = self.nxt(run)
        self.assertEqual(("build", "factory:builder", "implement the request in the intake (quick lane, no spec)"),
                         (n["stage"], n["agent"], n["reason"]))

    def test_quick_run_with_tracker_starts_at_ticket(self):
        self.configure(tracker={"provider": "command", "command": {"create": ["echo", "PRICE-9 https://t.example/9"]}})
        run, _ = self.new_quick()
        n = self.nxt(run)
        self.assertEqual(("ticket", f"factory ticket {run}"), (n["stage"], n["command"]))
        self.assertEqual("PRICE-9", json.loads(self.f("ticket", run).stdout)["key"])
        body = (self.run_dir(run) / "artifacts" / "ticket-body.md").read_text()
        for c in QUICK_CRITERIA:
            self.assertIn(f"- {c}", body)
        self.assertEqual("build", self.nxt(run)["stage"])

    def test_quick_happy_path(self):
        run, wt = self.new_quick()
        stages = []

        def step():
            n = self.nxt(run)
            stages.append(n["stage"])
            return n

        self.assertEqual("build", step()["stage"])
        self.commit(wt, "src/greet.txt", "hello\n")
        self.assertEqual("build", step()["stage"], "commits without a report are not a finished build")
        self.report(run, wt)
        self.assertEqual("verify", step()["stage"])
        self.f("verify", run)
        n = step()
        self.assertEqual(("review", ["factory:code-reviewer"]), (n["stage"], n["agents"]))
        self.assertEqual(QUICK_CRITERIA, n["acceptance_criteria"])
        self.assertEqual([], n["triage"]["outside_plan"])
        self.code_review(run, n["sha"])
        self.assertEqual("pr", step()["stage"])
        self.f("pr", run)
        gate = step()
        self.assertEqual("awaiting_merge", gate["stage"])
        self.assertEqual([], [s for s in stages if s in self.PLAN_STAGES], stages)
        body = self.f("show", run, "pr-body").stdout
        for c in QUICK_CRITERIA:
            self.assertIn(f"- [x] {c}", body)
        self.assertIn("quick lane", body)
        self.human(gate["approval_command"])
        self.assertEqual("done", self.nxt(run)["stage"])
        self.assertEqual("quick", self.meta(run)["lane"])
        self.assertEqual([], self.events(run, "rerouted"))

    def test_quick_timeline_starts_at_build_and_reroute_moves_to_discover(self):
        run, _ = self.new_quick()
        r = self.store().run(run)
        self.assertEqual("build", board.describe(r)["timeline"][0]["column"])
        r.set_lane("full", ["x"])
        c = board.describe(self.store().run(run))
        self.assertEqual("discover", c["timeline"][-1]["column"])
        self.assertEqual(self.events(run, "rerouted")[-1]["ts"], c["since"])

    def gates(self, run):
        return {g["key"]: g for g in board.describe(self.store().run(run))["gates"]}

    def test_board_skips_plan_gates_and_shows_checks(self):
        run, wt = self.new_quick()
        g = self.gates(run)
        for key in ("plan_review", "plan_approval"):
            self.assertEqual("skipped", g[key]["state"], key)
            self.assertTrue(g[key]["note"].startswith("Quick lane:"), g[key])
        self.commit(wt, "src/greet.txt", "hello\n")
        self.report(run, wt)
        self.f("verify", run)
        g = self.gates(run)
        self.assertEqual(("passed", "pending"), (g["verify"]["state"], g["code"]["state"]))
        self.code_review(run, self.head(wt))
        self.assertEqual("passed", self.gates(run)["code"]["state"])

        other, _ = self.new_quick("another quick thing")
        self.store().run(other).set_lane("full", ["x"])
        g = self.gates(other)
        self.assertEqual(("pending", "pending"), (g["plan_review"]["state"], g["plan_approval"]["state"]))
        self.assertEqual("discovery", self.nxt(other)["stage"])

    def head(self, wt):
        return sh(["git", "rev-parse", "HEAD"], wt).stdout.strip()

    def commits(self, run, wt):
        return sh(["git", "rev-list", f"{self.meta(run)['base_sha']}..HEAD"], wt).stdout.split()

    def assert_rerouted(self, run, wt, reason, commit):
        self.assertEqual("full", self.meta(run)["lane"])
        last = self.events(run, "rerouted")[-1]
        self.assertTrue(last["detail"].startswith("quick -> full:"), last)
        self.assertIn(reason, last["detail"])
        self.assertIn(commit, self.commits(run, wt))

    def test_quick_reroutes_on_each_reason(self):
        cases = [
            ("too many lines", "src/big.txt", self.lines(61), "61 changed lines, over the limit of 60"),
            ("risk path", "lib/hooks.py", "x = 1\n", "risk path changed: lib/hooks.py"),
            ("dependency", "package.json", '{"name": "x"}\n', "new dependency: lines added to package.json"),
            ("security signal", "src/b.py", 'subprocess.run(["ls"])\n', "added lines match security signals"),
            ("jvm signal", "src/B.java", "volatile int x;\n", "added lines match performance signals"),
        ]
        for name, path, body, reason in cases:
            with self.subTest(name):
                run, wt = self.new_quick(name)
                self.commit(wt, path, body)
                head = self.head(wt)
                n = self.nxt(run)
                self.assert_rerouted(run, wt, reason, head)
                self.assertEqual("discovery", n["stage"])
                self.assertEqual(1, len(self.events(run, "rerouted")))
                self.nxt(run)
                self.assertEqual(1, len(self.events(run, "rerouted")), "a full run is never rerouted again")

    def test_reroute_then_full_lane_rebuilds_on_commits(self):
        run, wt = self.new_quick()
        self.commit(wt, "src/greet.txt", "hello\n")
        self.report(run, wt)
        self.assertEqual("verify", self.nxt(run)["stage"])
        self.commit(wt, "src/big.txt", self.lines(61))
        head = self.head(wt)
        self.assertEqual("discovery", self.nxt(run)["stage"])
        self.discover(run)
        self.spec(run, wt)
        self.plan_review(run)
        gate = self.nxt(run)
        self.assertEqual(("awaiting_plan_approval", PLAN["acceptance_criteria"]),
                         (gate["stage"], gate["acceptance_criteria"]))
        self.human(gate["approval_command"])
        n = self.nxt(run)
        self.assertEqual(("build", "implement the approved plan"), (n["stage"], n["reason"]))
        self.assertEqual(head, self.head(wt))
        self.assertEqual(2, len(self.commits(run, wt)))

    def test_fix_commit_over_limit_reroutes(self):
        run, wt = self.new_quick()
        self.commit(wt, "src/greet.txt", "hello\n")
        self.report(run, wt)
        self.f("verify", run)
        n = self.nxt(run)
        self.assertEqual("review", n["stage"])
        self.code_review(run, n["sha"], BAD)
        n = self.nxt(run)
        self.assertEqual(("build", "address review findings"), (n["stage"], n["reason"]))
        self.assertEqual("quick", self.meta(run)["lane"])
        self.commit(wt, "src/greet.txt", "hello\n" + self.lines(60))
        head = self.head(wt)
        self.assertEqual("discovery", self.nxt(run)["stage"])
        self.assert_rerouted(run, wt, "61 changed lines", head)

    def test_direct_verify_review_pr_on_ineligible_quick_head_refused(self):
        approve = {**OK, "criteria": [{"status": "met", "evidence": "GreetTest#hello"}] * len(QUICK_CRITERIA)}
        for cmd in ("verify", "review", "pr"):
            with self.subTest(cmd):
                run, wt = self.new_quick(f"direct {cmd}")
                self.commit(wt, "src/big.txt", self.lines(61))
                head = self.head(wt)
                if cmd == "review":
                    p = self.f("review", run, "code", head, stdin=json.dumps(approve), ok=False)
                else:
                    p = self.f(cmd, run, ok=False)
                self.assertEqual(2, p.returncode, p.stdout + p.stderr)
                self.assertIn("moved to the full lane", p.stderr)
                art = self.run_dir(run) / "artifacts"
                self.assertFalse((art / "verify" / f"{head[:12]}.json").exists())
                self.assertFalse((art / "reviews" / f"{head[:12]}-code.json").exists())
                self.assertFalse((art / "pr.json").exists())
                self.assertEqual("full", self.meta(run)["lane"])
                self.assertEqual(1, len(self.events(run, "rerouted")))
        # The same review is accepted on a quick head within the limits.
        run, wt = self.new_quick("direct review ok")
        self.commit(wt, "src/greet.txt", "hello\n")
        self.f("review", run, "code", self.head(wt), stdin=json.dumps(approve))

    def test_eligible_quick_run_is_not_rerouted(self):
        run, wt = self.new_quick()
        self.commit(wt, "src/greet.txt", "hello\n")
        self.assertEqual("build", self.nxt(run)["stage"])
        self.report(run, wt)
        self.assertEqual("verify", self.nxt(run)["stage"])
        self.f("verify", run)
        self.assertEqual("review", self.nxt(run)["stage"])
        self.assertEqual("quick", self.meta(run)["lane"])
        self.assertEqual([], self.events(run, "rerouted"))

    def test_finished_quick_run_is_not_rerouted(self):
        for how, stage in (("cancelled", "cancelled"), ("merged", "done")):
            with self.subTest(how):
                run, wt = self.new_quick(how)
                self.commit(wt, "src/big.txt", self.lines(61))
                if how == "cancelled":
                    self.f("cancel", run, "--reason", "not needed")
                else:
                    fl.write_json(self.run_dir(run) / "artifacts" / "pr.json",
                                  {"url": "https://example.test/pr/1", "sha": self.head(wt),
                                   "merged": "2026-12-01T10:00:00Z"})
                self.assertEqual(stage, self.nxt(run)["stage"])
                self.assertEqual("quick", self.meta(run)["lane"])
                self.assertEqual([], self.events(run, "rerouted"))

    def test_agents_cannot_set_lane(self):
        run, wt = self.new_quick()
        self.commit(wt, "src/greet.txt", "hello\n")
        head = self.head(wt)
        for args in (("submit", run, "build-report", "--lane", "full"),
                     ("review", run, "code", head, "--lane", "full")):
            p = self.f(*args, stdin=REPORT, ok=False)
            self.assertEqual(2, p.returncode, args)
            self.assertIn("unrecognized arguments: --lane", p.stderr)
            self.assertEqual("quick", self.meta(run)["lane"])
        submits = [
            ("discovery", "--file", self.file(wt, "d.md", "found"), "--meta", self.file(wt, "q.json", [])),
            ("answers", "--file", self.file(wt, "a.md", "rates desk")),
            ("spec", "--file", self.file(wt, "spec.md", SPEC), "--meta", self.file(wt, "plan.json", PLAN)),
            ("build-report", "--file", self.file(wt, "b.md", REPORT)),
            ("pr-summary", "--file", self.file(wt, "s.md", "## Greeting\nsays hello\n")),
        ]
        for kind, *rest in submits:
            self.f("submit", run, kind, *rest)
            self.assertEqual("quick", self.meta(run)["lane"], kind)
        self.code_review(run, head)
        self.assertEqual("quick", self.meta(run)["lane"])
        self.assertEqual([], self.events(run, "rerouted"))


class FollowUp(Base):
    """A follow-up run starts with a finished run's approved spec and skips the plan gates."""
    REASON = "apply the follow-up request in the intake on top of the parent run's approved spec"
    CRITERIA = ["it works", "greetings are logged"]

    def store(self):
        return fl.Store(str(self.repo))

    def run_dir(self, run):
        return self.repo / ".git" / "factory" / "runs" / run

    def meta(self, run):
        return json.loads((self.run_dir(run) / "run.json").read_text())

    def done_run(self, title="parent thing", spec=SPEC):
        """A full run with one discovery question and its answer, driven to done."""
        run, wt = self.new(title)
        self.discover(run, ["which desk?"])
        self.f("submit", run, "answers", stdin="rates desk")
        self.spec(run, wt, spec)
        self.plan_review(run)
        self.human(self.nxt(run)["approval_command"])
        self.commit(wt, "src/B.java", "class B {}\n")
        self.report(run, wt)
        self.f("verify", run)
        self.review_all(run)
        self.f("pr", run)
        gate = self.nxt(run)
        self.assertEqual("awaiting_merge", gate["stage"], gate)
        self.human(gate["approval_command"])
        self.assertEqual("done", self.nxt(run)["stage"])
        return run, wt

    def new_follow_up(self, parent, intake=FOLLOW_INTAKE, title="follow up"):
        d = json.loads(self.f("new", "--title", title, "--follow-up", parent, stdin=intake).stdout)
        return d["run"], Path(d["worktree"])

    def merged(self, run, wt):
        """Record a merged PR directly, as `factory sync` would for a run merged on the host."""
        head = sh(["git", "rev-parse", "HEAD"], wt).stdout.strip()
        fl.write_json(self.run_dir(run) / "artifacts" / "pr.json",
                      {"url": "https://example.test/pr/1", "sha": head, "merged": "2026-12-01T10:00:00Z"})
        self.assertEqual("done", self.nxt(run)["stage"])

    def footprint(self):
        runs = self.repo / ".git" / "factory" / "runs"
        wts = self.repo / ".claude" / "worktrees"
        return (sorted(p.name for p in runs.iterdir()) if runs.exists() else [],
                sorted(p.name for p in wts.glob("factory-*")) if wts.exists() else [],
                sh(["git", "branch", "--list", "factory/*"], self.repo).stdout)

    def test_follow_up_copies_parent_spec(self):
        parent, _ = self.done_run()
        run, _ = self.new_follow_up(parent)
        meta = self.meta(run)
        self.assertEqual((parent, "full"), (meta["follow_up"], meta["lane"]))
        self.assertEqual(self.store().run(parent).spec_hash(), meta["inherited_spec"])
        self.assertEqual(meta["inherited_spec"], self.store().run(run).spec_hash())
        mine, theirs = self.run_dir(run) / "artifacts", self.run_dir(parent) / "artifacts"
        for name in ("spec.md", "plan.json", "discovery.md", "questions.json", "answers.md"):
            self.assertEqual((theirs / name).read_bytes(), (mine / name).read_bytes(), name)
        self.assertEqual(FOLLOW_INTAKE.strip() + "\n", (mine / "intake.md").read_text())
        for name in ("plan-reviews.json", "approvals.json", "build.json", "pr.json", "feedback.json"):
            self.assertTrue((theirs / name).exists() or name == "feedback.json", name)
            self.assertFalse((mine / name).exists(), name)
        created = [e for e in self.store().run(run).events() if e["kind"] == "created"]
        self.assertEqual(1, len(created))
        self.assertIn(f"follow-up of {parent}", created[0]["detail"])

    def test_follow_up_refuses_bad_parents(self):
        def unfinished():
            return self.new("unfinished")[0]

        def cancelled():
            run, _ = self.new("cancelled")
            self.f("cancel", run, "--reason", "not needed")
            return run

        def quick():
            d = json.loads(self.f("new", "--title", "quick", "--quick", stdin=QUICK_INTAKE).stdout)
            run, wt = d["run"], Path(d["worktree"])
            self.commit(wt, "src/greet.txt", "hello\n")
            self.merged(run, wt)
            return run

        def resubmitted():
            run, wt = self.done_run("resubmitted")
            self.spec(run, wt, SPEC + "v2")
            return run

        def resubmitted_follow_up():
            parent, _ = self.done_run("grandparent")
            run, wt = self.new_follow_up(parent, title="resubmitted follow up")
            self.commit(wt, "src/Log.java", "class Log {}\n")
            self.report(run, wt)
            self.merged(run, wt)
            self.spec(run, wt, SPEC + "v2")
            return run

        def never_built():
            run, wt = self.done_run("never built")
            self.spec(run, wt, SPEC + "v2")
            r = self.store().run(run)
            r.plan_review(r.spec_hash(), json.dumps(OK))
            self.assertEqual("done", self.nxt(run)["stage"])
            return run

        cases = [
            ("unknown", lambda: "nope", [], ["unknown run: nope"]),
            ("unfinished", unfinished, [], ["is at stage discovery, not done"]),
            ("cancelled", cancelled, [], ["is at stage cancelled, not done"]),
            ("quick lane", quick, [], ["has no spec to inherit"]),
            ("resubmitted spec", resubmitted, [], ["current spec was never approved"]),
            ("resubmitted follow-up", resubmitted_follow_up, [], ["current spec was never approved"]),
            ("never built", never_built, [], ["current spec was never built"]),
            ("with --quick", lambda: self.done_run("valid"), ["--quick"], ["cannot use the quick lane"]),
        ]
        for name, make, extra, words in cases:
            with self.subTest(name):
                parent = make()
                parent = parent[0] if isinstance(parent, tuple) else parent
                before = self.footprint()
                p = self.f("new", "--title", "follow up", "--follow-up", parent, *extra, stdin=FOLLOW_INTAKE, ok=False)
                self.assertNotEqual(0, p.returncode)
                for w in words:
                    self.assertIn(w, p.stderr)
                self.assertNotIn("Traceback", p.stderr)
                self.assertEqual(before, self.footprint())

    def review_with_criteria(self, run):
        n = self.nxt(run)
        self.assertEqual("review", n["stage"], n)
        for a in n["agents"]:
            r = a.split(":")[1].split("-")[0]
            self.f("review", run, r, n["sha"], stdin=json.dumps(verdict_for(r, OK, len(n["acceptance_criteria"]))))

    def finish(self, run, wt):
        """Drive a run that is at build through verify, reviews, PR and merge to done."""
        self.commit(wt, "src/Log.java", "class Log {}\n")
        self.report(run, wt)
        self.f("verify", run)
        self.review_with_criteria(run)
        self.f("pr", run)
        gate = self.nxt(run)
        self.assertEqual("awaiting_merge", gate["stage"], gate)
        self.human(gate["approval_command"])
        self.assertEqual("done", self.nxt(run)["stage"])

    def test_follow_up_starts_at_build(self):
        parent, _ = self.done_run()
        run, _ = self.new_follow_up(parent)
        n = self.nxt(run)
        self.assertEqual(("build", "factory:builder", self.REASON), (n["stage"], n["agent"], n["reason"]))

    def test_follow_up_with_tracker_starts_at_ticket(self):
        parent, _ = self.done_run()
        self.configure(tracker={"provider": "command", "command": {"create": ["echo", "PRICE-9 https://t.example/9"]}})
        run, _ = self.new_follow_up(parent)
        n = self.nxt(run)
        self.assertEqual(("ticket", f"factory ticket {run}"), (n["stage"], n["command"]))
        self.assertEqual("PRICE-9", json.loads(self.f("ticket", run).stdout)["key"])
        body = (self.run_dir(run) / "artifacts" / "ticket-body.md").read_text()
        for c in self.CRITERIA:
            self.assertIn(f"- {c}", body)
        n = self.nxt(run)
        self.assertEqual(("build", self.REASON), (n["stage"], n["reason"]))

    def test_follow_up_ticket_goal_is_the_request(self):
        parent, _ = self.done_run(spec=SPEC.replace("## Goal\nx\n", "## Goal\nParent goal: greet users\n"))
        self.configure(tracker={"provider": "command", "command": {"create": ["echo", "PRICE-9 https://t.example/9"]}})
        run, _ = self.new_follow_up(parent)
        self.f("ticket", run)
        body = (self.run_dir(run) / "artifacts" / "ticket-body.md").read_text()
        self.assertTrue(body.startswith(f"Follow-up to run `{parent}`.\n\nAlso log each greeting."), body)
        self.assertNotIn("Parent goal", body)
        for c in self.CRITERIA:
            self.assertIn(f"- {c}", body)

    def test_follow_up_still_needs_verify_reviews_and_merge_gate(self):
        parent, _ = self.done_run()
        run, wt = self.new_follow_up(parent)
        self.commit(wt, "src/Log.java", "class Log {}\n")
        self.report(run, wt)
        self.assertEqual("verify", self.nxt(run)["stage"])
        self.assertNotEqual(0, self.f("pr", run, ok=False).returncode)
        self.f("verify", run)
        n = self.nxt(run)
        self.assertEqual("review", n["stage"], n)
        self.assertIn("factory:code-reviewer", n["agents"])
        self.assertEqual(self.CRITERIA, n["acceptance_criteria"])
        p = self.f("review", run, "code", n["sha"], stdin=json.dumps(verdict_for("code", OK, 1)), ok=False)
        self.assertNotEqual(0, p.returncode)
        self.assertIn("one entry per acceptance criterion (2)", p.stderr)
        self.review_with_criteria(run)
        self.assertEqual("pr", self.nxt(run)["stage"])
        self.f("pr", run)
        gate = self.nxt(run)
        self.assertEqual("awaiting_merge", gate["stage"])
        body = self.f("show", run, "pr-body").stdout
        self.assertIn(f"inherited from run `{parent}`", body)
        for c in self.CRITERIA:
            self.assertIn(f"- [x] {c}", body)
        self.assertNotIn("Human approval", body)
        self.human(gate["approval_command"])
        self.assertEqual("done", self.nxt(run)["stage"])

    def test_follow_up_plan_feedback_needs_review_and_approval(self):
        parent, _ = self.done_run()
        run, wt = self.new_follow_up(parent)
        self.f("feedback", run, "plan", stdin="write the log to a file instead")
        n = self.nxt(run)
        self.assertEqual(("spec", "factory:planner", True), (n["stage"], n["agent"], n["revise"]))
        self.assertEqual(["write the log to a file instead"], n["human_feedback"])
        plan = {"touched_paths": ["src/"], "acceptance_criteria": ["greetings go to a file"]}
        self.spec(run, wt, SPEC + "log to a file\n", plan)
        self.assertEqual("plan_review", self.nxt(run)["stage"])
        self.plan_review(run)
        gate = self.nxt(run)
        self.assertEqual("awaiting_plan_approval", gate["stage"])
        self.human(gate["approval_command"])
        n = self.nxt(run)
        self.assertEqual(("build", "implement the approved plan"), (n["stage"], n["reason"]))
        self.assertEqual(["greetings go to a file"], self.store().run(run).acceptance())

    def test_follow_up_plan_feedback_after_build_started(self):
        parent, _ = self.done_run()
        run, wt = self.new_follow_up(parent)
        self.commit(wt, "src/Log.java", "class Log {}\n")
        self.report(run, wt)
        self.assertEqual("verify", self.nxt(run)["stage"])
        self.f("feedback", run, "plan", stdin="write the log to a file instead")
        n = self.nxt(run)
        self.assertEqual(("spec", "factory:planner", True), (n["stage"], n["agent"], n["revise"]))

    def test_follow_up_of_follow_up(self):
        parent, _ = self.done_run()
        child, wt = self.new_follow_up(parent, title="child")
        self.finish(child, wt)
        arts = self.run_dir(child) / "artifacts"
        self.assertFalse((arts / "plan-reviews.json").exists())
        stages = [a["stage"] for a in json.loads((arts / "approvals.json").read_text())]
        self.assertEqual(["awaiting_merge"], stages)
        grandchild, _ = self.new_follow_up(child, title="grandchild")
        n = self.nxt(grandchild)
        self.assertEqual(("build", self.REASON), (n["stage"], n["reason"]))
        self.assertEqual(self.store().run(parent).spec_hash(), self.meta(grandchild)["inherited_spec"])
        self.assertEqual(child, self.meta(grandchild)["follow_up"])

    def test_board_shows_inherited_plan_gates(self):
        parent, _ = self.done_run()
        run, _ = self.new_follow_up(parent)
        c = board.describe(self.store().run(run))
        g = {x["key"]: x for x in c["gates"]}
        for key in ("plan_review", "plan_approval"):
            self.assertEqual("inherited", g[key]["state"], key)
            self.assertIn(parent, g[key]["note"])
        self.assertEqual("build", self.nxt(run)["stage"])
        self.assertEqual("build", c["timeline"][0]["column"])
        self.assertEqual(parent, c["follow_up"])
        self.f("feedback", run, "plan", stdin="write the log to a file instead")
        g = {x["key"]: x["state"] for x in board.describe(self.store().run(run))["gates"]}
        self.assertEqual(("pending", "pending"), (g["plan_review"], g["plan_approval"]))
        self.assertEqual("spec", self.nxt(run)["stage"])

    def head(self, wt):
        return sh(["git", "rev-parse", "HEAD"], wt).stdout.strip()

    def commits(self, run, wt):
        return sh(["git", "rev-list", f"{self.meta(run)['base_sha']}..HEAD"], wt).stdout.split()

    def events(self, run, kind):
        return [e for e in self.store().run(run).events() if e["kind"] == kind]

    def assert_fold_step(self, n, parent, reason):
        """The planner step that folds the follow-up request into the parent's spec."""
        self.assertEqual(("spec", "factory:planner", True, parent),
                         (n["stage"], n.get("agent"), n.get("revise"), n.get("follow_up")), n)
        self.assertTrue(any(reason in r for r in n["plan_required"]), n)

    def test_follow_up_steps_carry_follow_up(self):
        parent, _ = self.done_run()
        run, wt = self.new_follow_up(parent)
        self.commit(wt, "src/Log.java", "class Log {}\n")
        self.report(run, wt)
        self.f("verify", run)
        n = self.nxt(run)
        self.assertEqual(("review", parent), (n["stage"], n.get("follow_up")), n)
        self.assertIn(f'"follow_up": "{parent}"', n["prompt"])
        full, fwt = self.to_build("full thing")
        self.commit(fwt, "src/B.java", "class B {}\n")
        self.report(full, fwt)
        self.f("verify", full)
        n = self.nxt(full)
        self.assertEqual("review", n["stage"])
        self.assertNotIn("follow_up", n)
        self.assertNotIn("follow_up", n["prompt"])

    def test_follow_up_at_limit_skips_plan_gates(self):
        parent, _ = self.done_run()
        run, wt = self.new_follow_up(parent)
        self.commit(wt, "src/big.txt", numbered_lines(60))
        n = self.nxt(run)
        self.assertEqual(("build", self.REASON), (n["stage"], n["reason"]))
        self.report(run, wt)
        self.assertEqual("verify", self.nxt(run)["stage"])
        self.f("verify", run)
        self.assertEqual("review", self.nxt(run)["stage"])
        self.assertEqual([], self.events(run, "plan_required"))
        self.assertNotIn("plan_required", self.meta(run))

    def test_oversized_follow_up_goes_through_plan_gates(self):
        parent, _ = self.done_run()
        run, wt = self.new_follow_up(parent)
        self.commit(wt, "src/big.txt", numbered_lines(61))
        head, count = self.head(wt), len(self.commits(run, wt))
        n = self.nxt(run)
        self.assert_fold_step(n, parent, "61 changed lines, over the limit of 60")
        marks = self.events(run, "plan_required")
        self.assertEqual(1, len(marks))
        self.assertIn("61 changed lines, over the limit of 60", marks[0]["detail"])
        self.assertEqual(n["plan_required"], self.meta(run)["plan_required"])
        self.assertEqual("full", self.meta(run)["lane"])
        self.assertEqual([], self.events(run, "rerouted"))
        self.assertEqual((head, count), (self.head(wt), len(self.commits(run, wt))))
        self.assert_fold_step(self.nxt(run), parent, "61 changed lines")
        self.assertEqual(1, len(self.events(run, "plan_required")), "a second next adds no event")

        p = self.f("submit", run, "spec", "--file", self.file(wt, "spec.md", SPEC),
                   "--meta", self.file(wt, "plan.json", PLAN), ok=False)
        self.assertEqual(2, p.returncode, p.stdout + p.stderr)
        self.assertIn("fold the follow-up request", p.stderr)
        self.assert_fold_step(self.nxt(run), parent, "61 changed lines")

        self.spec(run, wt, SPEC + "Also log each greeting.\n", FOLD_PLAN)
        n = self.nxt(run)
        self.assertEqual(("plan_review", "factory:plan-reviewer", parent),
                         (n["stage"], n.get("agent"), n.get("follow_up")), n)
        self.plan_review(run)
        gate = self.nxt(run)
        self.assertEqual("awaiting_plan_approval", gate["stage"], gate)
        self.human(gate["approval_command"])
        n = self.nxt(run)
        self.assertEqual(("build", "implement the approved plan"), (n["stage"], n["reason"]))
        self.assertEqual((head, count), (self.head(wt), len(self.commits(run, wt))))
        self.assertEqual(1, len(self.events(run, "plan_required")))

    def test_follow_up_size_reasons(self):
        parent, _ = self.done_run()
        cases = [("risk path", "lib/hooks.py", "x = 1\n", "risk path changed: lib/hooks.py"),
                 ("dependency", "package.json", '{"name": "x"}\n', "new dependency: lines added to package.json")]
        for name, path, body, reason in cases:
            with self.subTest(name):
                run, wt = self.new_follow_up(parent, title=name)
                self.commit(wt, path, body)
                self.assert_fold_step(self.nxt(run), parent, reason)
                self.assertEqual([reason], self.meta(run)["plan_required"])
                self.assertEqual([reason], [e["detail"] for e in self.events(run, "plan_required")])

    def test_follow_up_fix_commit_over_limit(self):
        parent, _ = self.done_run()
        run, wt = self.new_follow_up(parent)
        self.commit(wt, "src/Log.java", "class Log {}\n")
        self.report(run, wt)
        self.f("verify", run)
        n = self.nxt(run)
        self.assertEqual("review", n["stage"], n)
        self.f("review", run, "code", n["sha"],
               stdin=json.dumps(verdict_for("code", BAD, len(n["acceptance_criteria"]))))
        n = self.nxt(run)
        self.assertEqual(("build", "address review findings"), (n["stage"], n["reason"]))
        self.assertNotIn("plan_required", self.meta(run))
        self.commit(wt, "src/big.txt", numbered_lines(60))
        self.assert_fold_step(self.nxt(run), parent, "61 changed lines, over the limit of 60")

    def test_revert_does_not_undo_plan_required(self):
        parent, _ = self.done_run()
        run, wt = self.new_follow_up(parent)
        self.commit(wt, "src/big.txt", numbered_lines(61))
        self.assert_fold_step(self.nxt(run), parent, "61 changed lines")
        sh(["git", "rm", "-q", "src/big.txt"], wt)
        sh(["git", "commit", "-qm", "revert"], wt)
        self.assert_fold_step(self.nxt(run), parent, "61 changed lines")
        self.assertEqual(1, len(self.events(run, "plan_required")))

    def test_oversized_follow_up_refused_by_verify_review_pr(self):
        parent, _ = self.done_run()
        run, wt = self.new_follow_up(parent)
        self.commit(wt, "src/big.txt", numbered_lines(61))
        head = self.head(wt)
        approve = json.dumps(verdict_for("code", OK, len(self.CRITERIA)))
        for args in (("verify", run), ("verify", run), ("review", run, "code", head), ("pr", run)):
            with self.subTest(args[0]):
                p = self.f(*args, stdin=approve, ok=False)
                self.assertEqual(2, p.returncode, p.stdout + p.stderr)
                self.assertIn("goes through the plan gates", p.stderr)
                self.assertIn("61 changed lines, over the limit of 60", p.stderr)
                self.assertIn(f"factory next {run}", p.stderr)
        self.assertEqual(1, len(self.events(run, "plan_required")))
        art = self.run_dir(run) / "artifacts"
        self.assertFalse((art / "verify" / f"{head[:12]}.json").exists())
        self.assertFalse((art / "reviews" / f"{head[:12]}-code.json").exists())
        self.assertFalse((art / "pr.json").exists())

    def test_agents_cannot_set_or_clear_plan_required(self):
        parent, _ = self.done_run()
        run, wt = self.new_follow_up(parent)
        self.commit(wt, "src/Log.java", "class Log {}\n")
        head = self.head(wt)
        for args in (("submit", run, "build-report", "--plan-required", "x"),
                     ("review", run, "code", head, "--plan-required", "x")):
            p = self.f(*args, stdin=REPORT, ok=False)
            self.assertEqual(2, p.returncode, args)
            self.assertIn("unrecognized arguments: --plan-required", p.stderr)
            self.assertNotIn("plan_required", self.meta(run))
        submits = [
            ("discovery", "--file", self.file(wt, "d.md", "found"), "--meta", self.file(wt, "q.json", [])),
            ("answers", "--file", self.file(wt, "a.md", "rates desk")),
            ("spec", "--file", self.file(wt, "spec.md", SPEC), "--meta", self.file(wt, "plan.json", PLAN)),
            ("build-report", "--file", self.file(wt, "b.md", REPORT)),
            ("pr-summary", "--file", self.file(wt, "s.md", "## Log\nlogs greetings\n")),
        ]
        for kind, *rest in submits:
            self.f("submit", run, kind, *rest)
            self.assertNotIn("plan_required", self.meta(run), kind)
        self.f("review", run, "code", head, stdin=json.dumps(verdict_for("code", OK, len(self.CRITERIA))))
        self.assertNotIn("plan_required", self.meta(run))
        self.assertEqual([], self.events(run, "plan_required"))

        marked, mwt = self.new_follow_up(parent, title="marked")
        self.commit(mwt, "src/big.txt", numbered_lines(61))
        self.nxt(marked)
        reasons = self.meta(marked)["plan_required"]
        self.assertTrue(reasons)
        for kind, name, body in (("build-report", "b.md", REPORT), ("pr-summary", "s.md", "## Log\nlogs\n")):
            self.f("submit", marked, kind, "--file", self.file(mwt, name, body))
            self.assertEqual(reasons, self.meta(marked)["plan_required"], kind)
        self.assertEqual(1, len(self.events(marked, "plan_required")))

    def test_board_oversized_follow_up(self):
        parent, _ = self.done_run()
        run, wt = self.new_follow_up(parent)
        self.commit(wt, "src/big.txt", numbered_lines(61))
        self.assertEqual("spec", self.nxt(run)["stage"])
        r = self.store().run(run)
        c = board.describe(r)
        g = {x["key"]: x for x in c["gates"]}
        for key in ("plan_review", "plan_approval"):
            self.assertNotEqual("inherited", g[key]["state"], key)
            self.assertNotIn("Inherited", g[key]["note"], key)
        self.assertEqual(("pending", "pending"), (g["plan_review"]["state"], g["plan_approval"]["state"]))
        texts = [x["text"] for x in board.feed(r)]
        self.assertTrue(any("Follow-up too large to skip the plan gates" in t
                            and "61 changed lines, over the limit of 60" in t for t in texts), texts)
        self.assertEqual("plan", c["timeline"][-1]["column"])
        # The plan column starts at the event itself, not when the board happened to look.
        events = [{"ts": "2026-12-01T10:00:00Z", "kind": "created", "detail": ""},
                  {"ts": "2026-12-01T10:05:00Z", "kind": "plan_required", "detail": "61 changed lines"}]
        self.assertEqual([("build", "2026-12-01T10:00:00Z"), ("plan", "2026-12-01T10:05:00Z")],
                         [(x["column"], x["start"]) for x in board.timeline(r, events, "plan", False)])

    def test_agent_prompts_know_follow_ups(self):
        text = {name: (ROOT / "agents" / f"{name}.md").read_text() for name in ("code-reviewer", "planner",
                                                                              "plan-reviewer", "builder")}
        # One paragraph (a line of the step list) tells the reviewer how to read outside_plan.
        self.assertTrue(any("follow_up" in line and "outside_plan" in line
                            for line in text["code-reviewer"].splitlines()))
        self.assertIn("follow_up", text["planner"])
        self.assertIn("plan_required", text["planner"])
        self.assertIn("follow_up", text["plan-reviewer"])
        self.assertIn("or was sent through the plan gates", text["builder"])

    def test_follow_up_in_help(self):
        self.assertIn("--follow-up RUN", self.f("new", "--help").stdout)
        parent, _ = self.done_run()
        run, _ = self.new_follow_up(parent)
        self.assertEqual((parent, "full"), (self.meta(run)["follow_up"], self.meta(run)["lane"]))


class EndToEnd(Base):
    """Every lane driven only through the CLI, as the orchestrator and its agents drive it, to done."""

    def art(self, run):
        return self.repo / ".git" / "factory" / "runs" / run / "artifacts"

    def meta(self, run):
        return json.loads((self.art(run).parent / "run.json").read_text())

    def head(self, wt):
        return sh(["git", "rev-parse", "HEAD"], wt).stdout.strip()

    def commits(self, run, wt):
        return sh(["git", "rev-list", f"{self.meta(run)['base_sha']}..HEAD"], wt).stdout.split()

    def new_run(self, *args, intake="please add a thing", title="e2e thing"):
        d = json.loads(self.f("new", "--title", title, *args, stdin=intake).stdout)
        return d["run"], Path(d["worktree"])

    def review(self, run):
        """Every reviewer the review step asks for approves, accounting for each criterion."""
        n = self.nxt(run)
        self.assertEqual("review", n["stage"], n)
        for a in n["agents"]:
            r = a.split(":")[1].split("-")[0]
            self.f("review", run, r, n["sha"],
                   stdin=json.dumps(verdict_for(r, OK, len(n["acceptance_criteria"]))))
        return n

    def to_merge_gate(self, run, wt):
        """From committed work to the merge gate: report, verify, reviews, PR. Returns (review step, gate)."""
        self.report(run, wt)
        self.assertEqual("verify", self.nxt(run)["stage"])
        self.f("verify", run)
        step = self.review(run)
        self.assertEqual("pr", self.nxt(run)["stage"])
        self.f("pr", run)
        gate = self.nxt(run)
        self.assertEqual(("awaiting_merge", True), (gate["stage"], gate.get("needs_human")), gate)
        return step, gate

    def ship(self, run, wt):
        """to_merge_gate(), then the human approves the merge. Returns the review step."""
        step, gate = self.to_merge_gate(run, wt)
        self.human(gate["approval_command"])
        self.assertEqual("done", self.nxt(run)["stage"])
        return step

    def full_done(self, title="parent thing"):
        run, wt = self.to_build(title)
        self.commit(wt, "src/B.java", "class B {}\n")
        self.ship(run, wt)
        return run

    def assert_invariants(self, run):
        """What every lane ends with: passing checks and a code review at the merged head, and the
        human's merge approval for that head recorded before the merge."""
        self.assertEqual("done", self.nxt(run)["stage"])
        art = self.art(run)
        head = json.loads((art / "pr.json").read_text())["sha"]
        rec = json.loads((art / "verify" / f"{head[:12]}.json").read_text())
        self.assertEqual((head, True), (rec["sha"], rec["passed"]))
        code = json.loads((art / "reviews" / f"{head[:12]}-code.json").read_text())
        self.assertEqual((head, "approve"), (code["sha"], code["verdict"]))
        merge = [a for a in json.loads((art / "approvals.json").read_text()) if a["stage"] == "awaiting_merge"]
        self.assertEqual([head], [a["key"] for a in merge])
        events = fl.Store(str(self.repo)).run(run).events()
        approved = [i for i, e in enumerate(events)
                    if e["kind"] == "approved" and e["detail"].startswith("awaiting_merge by human via")]
        merged = [i for i, e in enumerate(events) if e["kind"] == "merged"]
        self.assertEqual(1, len(approved), events)
        self.assertEqual(1, len(merged), events)
        self.assertLess(approved[0], merged[0])

    def test_e2e_quick_run_passes(self):
        run, wt = self.new_run("--quick", intake=QUICK_INTAKE)
        n = self.nxt(run)
        self.assertEqual(("build", "factory:builder"), (n["stage"], n["agent"]))
        self.commit(wt, "src/greet.txt", "hello\n")
        step = self.ship(run, wt)
        self.assertEqual(QUICK_CRITERIA, step["acceptance_criteria"])
        self.assertEqual("quick", self.meta(run)["lane"])
        self.assertFalse((self.art(run) / "spec.md").exists())
        self.assert_invariants(run)

    def test_e2e_quick_run_rerouted_keeps_commits(self):
        run, wt = self.new_run("--quick", intake=QUICK_INTAKE)
        self.commit(wt, "src/big.txt", numbered_lines(61))
        big = self.head(wt)
        self.assertEqual("discovery", self.nxt(run)["stage"])
        self.assertEqual("full", self.meta(run)["lane"])
        self.discover(run)
        self.spec(run, wt)
        self.plan_review(run)
        self.human(self.nxt(run)["approval_command"])
        n = self.nxt(run)
        self.assertEqual(("build", "implement the approved plan"), (n["stage"], n["reason"]))
        self.commit(wt, "src/B.java", "class B {}\n")
        step = self.ship(run, wt)
        self.assertEqual(PLAN["acceptance_criteria"], step["acceptance_criteria"])
        self.assertIn(big, self.commits(run, wt))
        self.assert_invariants(run)

    def test_e2e_follow_up_of_merged_run(self):
        parent = self.full_done()
        run, wt = self.new_run("--follow-up", parent, intake=FOLLOW_INTAKE, title="follow up")
        n = self.nxt(run)
        self.assertEqual(("build", FollowUp.REASON), (n["stage"], n["reason"]))
        self.commit(wt, "src/Log.java", "class Log {}\n")
        step = self.ship(run, wt)
        self.assertEqual((FollowUp.CRITERIA, parent), (step["acceptance_criteria"], step["follow_up"]))
        self.assertFalse((self.art(run) / "plan-reviews.json").exists())
        self.assertNotIn("plan_required", self.meta(run))
        self.assert_invariants(parent)
        self.assert_invariants(run)

    def test_e2e_oversized_follow_up_keeps_commits(self):
        parent = self.full_done()
        run, wt = self.new_run("--follow-up", parent, intake=FOLLOW_INTAKE, title="big follow up")
        self.commit(wt, "src/big.txt", numbered_lines(61))
        big = self.head(wt)
        n = self.nxt(run)
        self.assertEqual(("spec", "factory:planner", parent), (n["stage"], n["agent"], n["follow_up"]))
        self.assertIn("61 changed lines, over the limit of 60", n["plan_required"])
        self.spec(run, wt, SPEC + "Also log each greeting.\n", FOLD_PLAN)
        self.assertEqual("plan_review", self.nxt(run)["stage"])
        self.plan_review(run)
        gate = self.nxt(run)
        self.assertEqual("awaiting_plan_approval", gate["stage"], gate)
        self.human(gate["approval_command"])
        n = self.nxt(run)
        self.assertEqual(("build", "implement the approved plan"), (n["stage"], n["reason"]))
        step = self.ship(run, wt)
        self.assertEqual(FOLD_PLAN["acceptance_criteria"], step["acceptance_criteria"])
        self.assertIn(big, self.commits(run, wt))
        self.assertEqual("full", self.meta(run)["lane"])
        self.assert_invariants(run)

    def test_e2e_full_run_security_skipped(self):
        run, wt = self.to_build()
        self.commit(wt, "src/B.java", "class B {}\n")
        step = self.ship(run, wt)
        self.assertEqual(["factory:code-reviewer"], step["agents"])
        self.assertNotIn("follow_up", step)
        self.assertIn("security review: skipped", self.f("show", run, "pr-body").stdout)
        self.assert_invariants(run)

    def test_e2e_merge_gate_refuses_open_then_accepts_merged(self):
        run, wt = self.to_build()
        self.commit(wt, "src/B.java", "class B {}\n")
        _, gate = self.to_merge_gate(run, wt)
        MergeGate.fake_host(self, "OPEN")
        out = self.human(gate["approval_command"])
        self.assertIn("block", out)
        self.assertIn("OPEN", out)
        self.assertEqual("awaiting_merge", self.nxt(run)["stage"])
        self.assertNotIn("merged", json.loads((self.art(run) / "pr.json").read_text()))
        self.assertEqual([], [a for a in json.loads((self.art(run) / "approvals.json").read_text())
                              if a["stage"] == "awaiting_merge"])
        MergeGate.fake_host(self, "MERGED 2026-12-01T10:00:00Z")
        self.human(self.nxt(run)["approval_command"])
        self.assertEqual("done", self.nxt(run)["stage"])
        self.assertEqual("2026-12-01T10:00:00Z", json.loads((self.art(run) / "pr.json").read_text())["merged"])
        self.assertEqual(2, len(MergeGate.host_calls(self)))
        self.assert_invariants(run)

    def test_no_lane_skips_verify_review_or_merge_gate(self):
        for lane in ("quick", "follow-up", "full"):
            with self.subTest(lane):
                if lane == "quick":
                    run, wt = self.new_run("--quick", intake=QUICK_INTAKE, title="quick gates")
                elif lane == "follow-up":
                    run, wt = self.new_run("--follow-up", self.full_done(), intake=FOLLOW_INTAKE,
                                           title="follow-up gates")
                else:
                    run, wt = self.to_build("full gates")
                self.commit(wt, "src/greet.txt", "hello\n")
                self.report(run, wt)
                p = self.f("pr", run, ok=False)
                self.assertEqual(2, p.returncode, p.stdout + p.stderr)
                self.assertIn("gates not satisfied; run is at stage verify", p.stderr)
                self.f("verify", run)
                p = self.f("pr", run, ok=False)
                self.assertEqual(2, p.returncode, p.stdout + p.stderr)
                self.assertIn("gates not satisfied; run is at stage review", p.stderr)
                self.assertFalse((self.art(run) / "pr.json").exists())
                self.review(run)
                self.f("pr", run)
                gate = self.nxt(run)
                self.assertEqual(("awaiting_merge", True), (gate["stage"], gate.get("needs_human")), gate)
                p = self.f("approve", run, gate["approval_command"].split()[-1], ok=False)
                self.assertEqual(2, p.returncode, p.stdout + p.stderr)
                self.assertIn("your own terminal", p.stderr)
                self.assertEqual("awaiting_merge", self.nxt(run)["stage"])
                self.assertNotIn("merged", json.loads((self.art(run) / "pr.json").read_text()))

class Release(unittest.TestCase):
    def test_version_and_changelog(self):
        self.assertEqual("2.3.0", json.loads((ROOT / ".claude-plugin" / "plugin.json").read_text())["version"])
        self.assertRegex((ROOT / "CHANGELOG.md").read_text(), r"(?m)^##\s+\[?2\.3\.0\b")
        readme = (ROOT / "README.md").read_text()
        for word in ("--quick", "--follow-up", "routing.quick_lane", "plan gates"):
            self.assertIn(word, readme)
        for stale in ("not yet acted on", "does not act on it yet"):
            self.assertNotIn(stale, readme)
        skill = (ROOT / "skills" / "run" / "SKILL.md").read_text()
        for word in ("--quick", "--follow-up", "plan gates"):
            self.assertIn(word, skill)


# --------------------------------------------------------------------------- throughput (2.3.0)
def with_model(mid, model, inp=10, out=20):
    """An assistant transcript line that names its model."""
    return json.dumps({"type": "assistant", "message": {
        "id": mid, "model": model, "role": "assistant", "content": [{"type": "text", "text": "ok"}],
        "usage": {"input_tokens": inp, "output_tokens": out}}})


class Throughput(Base):
    """Shared steps: a run with a finished build, checks and reviews."""

    def built(self, run, wt, path="src/b.txt", body="b\n", criteria=1):
        self.commit(wt, path, body)
        self.report(run, wt)
        self.f("verify", run)
        self.review_all(run, {"code": verdict_for("code", OK, criteria)})
        self.assertEqual("pr", self.nxt(run)["stage"])

    def store(self):
        return fl.Store(str(self.repo))


class ReviewLinks(Throughput):
    def test_human_gates_link_to_the_plan_and_the_board(self):
        run, wt = self.new()
        self.discover(run)
        self.spec(run, wt)
        self.plan_review(run)
        gate = self.nxt(run)
        self.assertEqual("awaiting_plan_approval", gate["stage"])
        self.assertEqual(f"http://127.0.0.1:8787/#open=card:0:{run}&doc=spec.md&mode=review", gate["review_url"])
        self.assertTrue(gate["spec_path"].endswith("/spec.md") and Path(gate["spec_path"]).is_file(), gate)
        self.assertEqual((False, "factory dashboard --detach"), (gate["board_running"], gate["board_command"]))
        # A running board for two repositories, this one second: its port and index are used.
        fl.write_json(self.store().root / "dashboard.json",
                      {"pid": os.getpid(), "port": 9911, "repos": ["/elsewhere", str(self.repo)]})
        gate = self.nxt(run)
        self.assertEqual(f"http://127.0.0.1:9911/#open=card:1:{run}&doc=spec.md&mode=review", gate["review_url"])
        self.assertTrue(gate["board_running"])
        self.assertNotIn("board_command", gate)
        # Agent steps carry no links.
        self.human(gate["approval_command"])
        self.assertNotIn("review_url", self.nxt(run))

    def test_quick_lane_gate_links_the_intake(self):
        d = json.loads(self.f("new", "--title", "q", "--quick", stdin=QUICK_INTAKE).stdout)
        run, wt = d["run"], Path(d["worktree"])
        self.built(run, wt, criteria=len(QUICK_CRITERIA))
        self.f("pr", run)
        gate = self.nxt(run)
        self.assertEqual("awaiting_merge", gate["stage"])
        self.assertTrue(gate["spec_path"].endswith("/intake.md"), gate)


class Feedback(Throughput):
    def test_feedback_typed_in_any_session_is_recorded_by_the_hook(self):
        run, wt = self.new()
        self.discover(run)
        self.spec(run, wt)
        out = json.loads(self.human(f"/factory:feedback {run} plan use the existing cache\nand keep it small"))
        self.assertIn("feedback on the plan recorded", out["hookSpecificOutput"]["additionalContext"])
        self.assertIn(f"/factory:run {run}", out["hookSpecificOutput"]["additionalContext"])
        n = self.nxt(run)
        self.assertEqual(("spec", "factory:planner"), (n["stage"], n["agent"]))
        self.assertEqual(["use the existing cache\nand keep it small"], n["human_feedback"])
        # Code feedback before any build, and unknown runs, are refused with a reason.
        self.assertIn("no build yet", json.loads(self.human(f"/factory:feedback {run} code fix it"))["reason"])
        self.assertIn("unknown run", json.loads(self.human("/factory:feedback nope plan x"))["reason"])
        self.assertEqual("", self.human(f"/factory:feedback {run} plan"))      # no text: not a feedback command

    def test_feedback_skill_exists_and_is_human_only(self):
        text = (ROOT / "skills" / "feedback" / "SKILL.md").read_text()
        self.assertIn("disable-model-invocation: true", text)
        self.assertIn("autopilot", text)


class ModelTags(Throughput):
    def hook(self, wt, kind, agent, agent_id, **extra):
        ev = {"cwd": str(wt), "hook_event_name": kind, "agent_type": agent, "agent_id": agent_id, **extra}
        return sh([*HOOK, "track"], wt, json.dumps(ev))

    def test_declared_then_actual_model(self):
        run, wt = self.new()
        r = self.store().run(run)
        self.hook(wt, "SubagentStart", "factory:builder", "b1")
        self.assertEqual({"declared": "opus", "effort": "high", "actual": None}, board.describe(r)["models"]["builder"])
        session = Path(self.tmp.name) / "t" / "session.jsonl"
        sub = session.with_suffix("") / "subagents" / "agent-b1.jsonl"
        sub.parent.mkdir(parents=True)
        session.write_text("")
        sub.write_text(json.dumps({"type": "assistant", "message": {"model": "<synthetic>"}}) + "\n")
        self.hook(wt, "PostToolUse", "factory:builder", "b1", tool_name="Read", transcript_path=str(session))
        self.assertIsNone(board.describe(r)["models"]["builder"]["actual"])
        with sub.open("a") as f:
            f.write(with_model("m1", "claude-opus-5-5") + "\n")
        self.hook(wt, "PostToolUse", "factory:builder", "b1", tool_name="Read", transcript_path=str(session))
        self.assertEqual("claude-opus-5-5", board.describe(r)["models"]["builder"]["actual"])
        with sub.open("a") as f:
            f.write(with_model("m2", "claude-sonnet-5-5", 1, 2) + "\n")
        self.hook(wt, "SubagentStop", "factory:builder", "b1", transcript_path=str(session))
        rec = json.loads((r.dir / "usage.jsonl").read_text())
        self.assertEqual("claude-sonnet-5-5", rec["model"])
        sp = board.describe(r)["spend"]
        self.assertEqual("claude-sonnet-5-5", sp["roles"][0]["model"])
        self.assertEqual([{"model": "claude-sonnet-5-5", "input": 11, "output": 22, "cache_read": 0, "cache_write": 0}],
                         sp["by_model"])

    def test_declared_model_reads_frontmatter_only(self):
        sys.path.insert(0, str(ROOT / "lib"))
        import hooks
        self.assertEqual({"declared": "opus", "effort": "high"}, hooks.declared_model("planner"))
        self.assertEqual({"declared": None, "effort": None}, hooks.declared_model("../etc/passwd"))
        self.assertEqual({"declared": None, "effort": None}, hooks.declared_model("no-such-agent"))


class PlanReviewPage(Throughput):
    def test_review_data_and_spec_diff(self):
        run, wt = self.new()
        self.discover(run, ["which desk?"])
        self.f("submit", run, "answers", stdin="rates desk")
        self.spec(run, wt)
        self.plan_review(run, BAD)
        v2 = SPEC.replace("## Design\nx\n", "## Design\nx\n## Diagrams\n```mermaid\nflowchart LR\n  A --> B\n```\n")
        self.spec(run, wt, text=v2)
        data = board.review(self.store().run(run))
        self.assertEqual(("x", 2, False), (data["goal"], data["spec"]["version"], data["plan_review"]["current"]))
        self.assertEqual(1, data["previous"]["version"])
        self.assertIn({"op": "add", "text": "```mermaid"}, data["previous"]["diff"])
        self.assertTrue(data["has_diagrams"])
        self.assertEqual("which desk?", data["discovery"]["questions"][0]["question"])
        self.assertIsNone(data["approval_command"])
        self.plan_review(run)
        data = board.review(self.store().run(run))
        self.assertEqual(("approve", True, 2), (data["plan_review"]["verdict"], data["plan_review"]["current"],
                                                data["plan_review"]["rounds"]))
        self.assertEqual(self.nxt(run)["approval_command"], data["approval_command"])
        self.assertEqual(f"/factory:feedback {run} plan ", data["feedback_command"])
        self.assertEqual(["src/"], data["touches"])

    def test_html_export_is_self_contained_and_escaped(self):
        run, wt = self.new()
        self.discover(run)
        self.spec(run, wt, text=SPEC.replace("## Goal\nx", "## Goal\nx </script><script>alert(1)</script> <!--"))
        out = Path(self.tmp.name) / "review.html"
        path = self.f("show", run, "spec", "--html", "--out", str(out)).stdout.strip()
        self.assertEqual(out.resolve(), Path(path).resolve())
        page = out.read_text()
        self.assertIn("window.FACTORY_REVIEW", page)
        self.assertNotIn("<script>alert(1)", page)
        self.assertNotIn("http://127.0.0.1", page.split("window.FACTORY_REVIEW")[0])
        for part in re.findall(r"<script>(.*?)</script>", page, re.S):
            self.assertNotIn("<!--", part)
        self.assertNotEqual(0, self.f("show", run, "plan", "--html", ok=False).returncode)


class SelectiveVerify(Throughput):
    def setUp(self):
        super().setUp()
        self.log = Path(self.tmp.name) / "verify.log"
        self.configure(verify=[{"cmd": f"echo src >> {self.log}", "paths": ["src/"]},
                               {"cmd": f"echo docs >> {self.log}", "paths": ["docs/"]},
                               f"echo all {{changed_files}} / {{changed_dirs}} >> {self.log}"])

    def test_commands_follow_the_diff(self):
        run, wt = self.to_build()
        self.commit(wt, "src/b c.txt", "x\n")
        self.report(run, wt)
        rec = json.loads(self.f("verify", run).stdout)
        self.assertEqual([f"echo src >> {self.log}", f"echo all {{changed_files}} / {{changed_dirs}} >> {self.log}"],
                         [r["cmd"] for r in rec["results"]])
        self.assertEqual(("diff", [f"echo docs >> {self.log}"]), (rec["selection"]["mode"], rec["selection"]["skipped"]))
        self.assertEqual(["src", "all src/b c.txt / src"], self.log.read_text().splitlines())
        self.assertIn("skipped, the diff does not touch their paths", self.f("show", run, "verify-log").stdout)
        self.review_all(run)
        self.assertIn(f"`echo docs >> {self.log}` skipped", self.store().run(run).pr_body())

    def test_risk_paths_and_unmatched_diffs_run_everything(self):
        run, wt = self.to_build()
        self.commit(wt, "migrations/1.sql", "x\n")
        self.report(run, wt)
        sel = self.store().run(run).verify_selection(self.store().config())
        self.assertEqual(("all", 3), (sel["mode"], len(sel["run"])))
        self.assertIn("risk path changed: migrations/1.sql", sel["reasons"][0])
        self.configure(verify=[{"cmd": "true", "paths": ["docs/"]}])
        run2, wt2 = self.to_build("other")
        self.commit(wt2, "src/c.txt", "x\n")
        sel = self.store().run(run2).verify_selection(self.store().config())
        self.assertEqual((["true"], ["no command's paths match the diff"]), ([e["cmd"] for e in sel["run"]], sel["reasons"]))

    def test_last_epic_item_runs_everything(self):
        e = json.loads(self.f("epic", "new", "--title", "big", stdin="epic").stdout)["epic"]
        item = {"key": "only", "title": "only", "description": "d", "depends_on": [], "touches": ["src/"],
                "acceptance_criteria": ["ok"]}
        self.f("epic", "plan", e, stdin=json.dumps({"items": [item]}))
        self.human(json.loads(self.f("epic", "show", e).stdout)["approval_command"])
        self.f("epic", "dispatch", e)
        run = json.loads(self.f("epic", "show", e).stdout)["items"][0]["run"]
        r = self.store().run(run)
        self.commit(r.wt, "src/z.txt", "z\n")
        sel = r.verify_selection(self.store().config())
        self.assertEqual("all", sel["mode"])
        self.assertIn(f"last item of epic {e}", sel["reasons"])

    def test_config_shapes(self):
        for bad in ([{"cmd": ""}], [{"cmd": "x", "bogus": 1}], [{"cmd": "x", "paths": "src/"}], [3]):
            self.configure(verify=bad)
            self.assertIn("verify must be", self.f("doctor", "--offline", ok=False).stdout)
        self.configure(verify=["true"], verify_concurrency=0)
        self.assertIn("verify_concurrency", self.f("doctor", "--offline", ok=False).stdout)


class VerifySlots(Throughput):
    def test_verify_waits_for_a_free_slot_and_shows_queued(self):
        self.configure(verify_concurrency=1)
        run, wt = self.to_build()
        self.commit(wt, "src/b.txt", "b\n")
        self.report(run, wt)
        store = self.store()
        marker = store.run(run).dir / "verifying.json"
        with store.lock("verify-slot-0", timeout=1, stale=float("inf")):
            p = subprocess.Popen([*CLI, "verify", run], cwd=self.repo, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            for _ in range(100):
                if (fl.read_json(marker) or {}).get("queued"):
                    break
                time.sleep(0.05)
            self.assertTrue(fl.read_json(marker)["queued"])
            card = board.describe(store.run(run))
            gate = next(g for g in card["gates"] if g["key"] == "verify")
            self.assertEqual("pending", gate["state"])
            self.assertIn("Queued for verify", gate["note"])
            self.assertIsNone(p.poll())
        out, err = p.communicate(timeout=60)
        self.assertEqual(0, p.returncode, err)
        self.assertTrue(json.loads(out)["passed"])
        self.assertFalse(marker.exists())


class ExclusivePaths(Throughput):
    def item(self, key, touches, **kw):
        return {"key": key, "title": key, "description": "d", "depends_on": [], "touches": touches,
                "acceptance_criteria": ["ok"], **kw}

    def plan(self, items):
        e = json.loads(self.f("epic", "new", "--title", "big", stdin="epic").stdout)["epic"]
        self.f("epic", "plan", e, stdin=json.dumps({"contracts": "c", "items": items}))
        self.human(json.loads(self.f("epic", "show", e).stdout)["approval_command"])
        return e

    def test_overlap_runs_in_parallel_and_exclusive_paths_hold(self):
        self.configure(epic={"max_active": 10, "exclusive_paths": ["*package-lock.json", "db/migrations/"],
                             "hold_on_overlap": False})
        e = self.plan([self.item("a", ["shared/", "a/"]), self.item("b", ["shared/x.py", "b/"]),
                       self.item("c", ["web/package-lock.json"]), self.item("d", ["web/package-lock.json", "d/"]),
                       self.item("m", ["db/"]), self.item("n", ["db/migrations/002.sql"])])
        self.f("epic", "dispatch", e)
        items = {i["key"]: i for i in json.loads(self.f("epic", "show", e).stdout)["items"]}
        self.assertEqual(["active", "active", "active", "held", "active", "held"],
                         [items[k]["state"] for k in "abcdmn"])
        self.assertEqual((["c"], ["*package-lock.json"]), (items["d"]["blocked_by"], items["d"]["held_on"]))
        self.assertEqual(["db/migrations/"], items["n"]["held_on"])

    def test_actual_diff_of_an_active_item_counts(self):
        self.configure(epic={"max_active": 10, "exclusive_paths": ["VERSION"], "hold_on_overlap": False})
        e = self.plan([self.item("a", ["a/"]), self.item("b", ["VERSION", "b/"], depends_on=[])])
        self.f("epic", "dispatch", e, "--limit", "1")
        items = {i["key"]: i for i in json.loads(self.f("epic", "show", e).stdout)["items"]}
        self.assertEqual("ready", items["b"]["state"])
        self.commit(self.store().run(items["a"]["run"]).wt, "VERSION", "2\n")
        items = {i["key"]: i for i in json.loads(self.f("epic", "show", e).stdout)["items"]}
        self.assertEqual(("held", ["VERSION"]), (items["b"]["state"], items["b"]["held_on"]))

    def test_quick_lane_items(self):
        e = self.plan([self.item("q", ["src/"], lane="quick")])
        self.f("epic", "dispatch", e)
        run = json.loads(self.f("epic", "show", e).stdout)["items"][0]["run"]
        self.assertEqual("quick", self.store().run(run).lane)
        self.assertEqual(["ok"], self.store().run(run).acceptance())
        bad = json.loads(self.f("epic", "new", "--title", "bad", stdin="epic").stdout)["epic"]
        p = self.f("epic", "plan", bad, stdin=json.dumps({"items": [self.item("x", ["src/"], lane="fast")]}), ok=False)
        self.assertIn("lane must be full or quick", p.stderr)

    def test_config_is_checked(self):
        self.configure(epic={"max_active": 3, "exclusive_paths": "VERSION", "hold_on_overlap": False})
        self.assertIn("epic.exclusive_paths", self.f("doctor", "--offline", ok=False).stdout)
        self.configure(epic={"max_active": 3, "exclusive_paths": [], "hold_on_overlap": "yes"})
        self.assertIn("epic.hold_on_overlap", self.f("doctor", "--offline", ok=False).stdout)


def chrome() -> str | None:
    """A Chrome or Chromium binary for the browser smoke tests, or None (those tests are skipped)."""
    for c in (os.environ.get("CHROME"), "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
              shutil.which("google-chrome"), shutil.which("chromium"), shutil.which("chromium-browser")):
        if c and Path(c).exists():
            return c
    return None


class BoardInBrowser(Throughput):
    """The board really renders: a snapshot replayed in headless Chrome must produce every card.
    Static checks cannot see a component that throws while rendering and blanks the page."""

    def dom(self, page: str, budget=4000) -> str:
        exe = chrome()
        if not exe:
            self.skipTest("no Chrome or Chromium; set CHROME to run the browser smoke tests")
        path = Path(self.tmp.name) / "page.html"
        path.write_text(page)
        p = subprocess.run([exe, "--headless=new", "--disable-gpu", "--no-first-run",
                            f"--user-data-dir={Path(self.tmp.name) / 'chrome'}", f"--virtual-time-budget={budget}",
                            "--dump-dom", path.as_uri()], capture_output=True, text=True, timeout=120)
        return p.stdout

    def replay(self, snap) -> str:
        web = ROOT / "lib" / "web"
        data = json.dumps({"frames": [{"snap": snap, "hold": 60000}], "artifacts": {}}).replace("</", "<\\/")
        scripts = [(web / "vendor" / "preact-htm.js").read_text(), f"window.FACTORY_REPLAY={data};",
                   (web / "review.js").read_text(), (web / "app.js").read_text()]
        return ('<!doctype html><html><head><meta charset="utf-8"><style>' + (web / "app.css").read_text()
                + '</style></head><body><div id="app"></div>'
                + "".join(f"<script>{x}</script>" for x in scripts) + "</body></html>")

    def test_floor_renders_every_card_with_epics_and_conflicts(self):
        self.configure(epic={"max_active": 2, "exclusive_paths": ["VERSION"], "hold_on_overlap": False})
        items = [{"key": k, "title": f"item {k}", "description": "d", "depends_on": deps, "touches": t,
                  "acceptance_criteria": ["ok"]}
                 for k, deps, t in (("a", [], ["VERSION", "a/"]), ("b", [], ["b/"]), ("c", ["a"], ["c/"]),
                                    ("d", [], ["VERSION"]), ("e", [], ["e/"]))]
        e = json.loads(self.f("epic", "new", "--title", "big", stdin="epic").stdout)["epic"]
        self.f("epic", "plan", e, stdin=json.dumps({"items": items}))
        self.human(json.loads(self.f("epic", "show", e).stdout)["approval_command"])
        self.f("epic", "dispatch", e)
        e2 = json.loads(self.f("epic", "new", "--title", "unapproved", stdin="epic").stdout)["epic"]
        self.f("epic", "plan", e2, stdin=json.dumps({"items": items[:1]}))
        x, wx = self.new("first")
        y, wy = self.new("second")
        self.commit(wx, "src/A.java", "class A { int x; }\n")
        self.commit(wy, "src/A.java", "class A { int y; }\n")
        self.f("conflicts")
        sys.path.insert(0, str(ROOT / "lib"))
        import dashboard
        snap = dashboard.Snapshots([self.store()]).take()
        states = sorted(i["state"] for i in json.loads(self.f("epic", "show", e).stdout)["items"])
        self.assertEqual(["active", "active", "held", "ready", "waiting"], states)
        dom = self.dom(self.replay(snap))
        dom = dom[dom.index('<div id="app">'):dom.index("<script>")]      # what rendered, not the inlined code
        # 2 active items and 2 runs, 3 backlog items, and the unapproved epic's plan card plus its item.
        self.assertEqual(9, len(re.findall(r'<article class="card ', dom)), dom[-3000:])
        self.assertIn("Conflicts with", dom)
        self.assertIn("both change VERSION", dom)
        self.assertNotIn("Reading the factories", dom)

    def test_exported_plan_review_page_renders(self):
        run, wt = self.new()
        self.discover(run)
        self.spec(run, wt)
        self.plan_review(run)
        out = Path(self.tmp.name) / "review.html"
        self.f("show", run, "spec", "--html", "--out", str(out))
        dom = self.dom(out.read_text())
        dom = dom[dom.index('<div id="app">'):dom.index("<script>")]
        self.assertIn("plan-review", dom)
        self.assertIn(self.nxt(run)["approval_command"], dom)


class Remote(Throughput):
    """A bare origin, so runs start from origin/main and the base can move under them."""

    def setUp(self):
        super().setUp()
        self.origin = Path(self.tmp.name).resolve() / "origin.git"
        sh(["git", "init", "-q", "--bare", "-b", "main", str(self.origin)], self.repo)
        sh(["git", "remote", "add", "origin", str(self.origin)], self.repo)
        (self.repo / "src" / "m.txt").write_text("".join(f"{i}\n" for i in range(1, 11)))
        sh(["git", "add", "-A"], self.repo)
        sh(["git", "commit", "-qm", "m"], self.repo)
        sh(["git", "push", "-q", "origin", "main"], self.repo)

    def upstream(self, path, body):
        """Someone else's change lands on origin/main."""
        p = self.repo / path
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(body)
        sh(["git", "add", "-A"], self.repo)
        sh(["git", "commit", "-qm", f"upstream {path}"], self.repo)
        sh(["git", "push", "-q", "origin", "main"], self.repo)


class Refresh(Remote):
    def test_clean_refresh_with_the_same_change_carries_reviews(self):
        self.configure(refresh={"max_behind_commits": 0})
        run, wt = self.to_build()
        self.built(run, wt)
        old = self.store().run(run).head()
        self.upstream("docs/other.md", "x\n")
        n = self.nxt(run)
        self.assertEqual(("refresh", f"factory refresh {run}"), (n["stage"], n["command"]))
        self.assertIn("1 commits behind origin/main", n["why"])
        self.assertNotEqual(0, self.f("pr", run, ok=False).returncode)
        rec = json.loads(self.f("refresh", run).stdout)
        self.assertEqual("carried", rec["state"])
        r = self.store().run(run)
        head = r.head()
        self.assertEqual(old, r.reviews_at(head)["code"]["carried_from"])
        self.assertEqual(["src/b.txt"], r.changed_files())
        self.assertEqual("verify", self.nxt(run)["stage"], "only verify runs again")
        self.f("verify", run)
        self.assertEqual("pr", self.nxt(run)["stage"])
        self.assertEqual(0, len(r.failed_shas()))
        self.assertIn(f"carried over from `{old[:12]}`", r.pr_body())
        self.assertEqual("carried", board.describe(r)["refresh"]["state"])

    def test_clean_refresh_with_a_changed_patch_is_reviewed_again(self):
        self.configure(refresh={"max_behind_commits": 0})
        run, wt = self.to_build()
        self.built(run, wt, "src/m.txt", "".join(f"{i}\n" for i in range(1, 11)).replace("4\n", "four\n"))
        self.upstream("src/m.txt", "".join(f"{i}\n" for i in range(1, 11)).replace("6\n", "six\n"))
        rec = json.loads(self.f("refresh", run).stdout)
        self.assertEqual("clean", rec["state"])
        self.f("verify", run)
        self.assertEqual("review", self.nxt(run)["stage"])

    def test_conflicts_go_to_the_builder_even_without_a_behind_limit(self):
        self.configure(refresh={"max_behind_commits": None})
        run, wt = self.to_build()
        self.built(run, wt, "src/A.java", "class A { int mine; }\n")
        self.upstream("docs/x.md", "x\n")
        self.assertEqual("pr", self.nxt(run)["stage"], "behind but not conflicting, with no limit")
        self.upstream("src/A.java", "class A { int theirs; }\n")
        n = self.nxt(run)
        self.assertEqual(("refresh", ["src/A.java"]), (n["stage"], n["conflicts"]))
        rec = json.loads(self.f("refresh", run).stdout)
        self.assertEqual(("conflict", ["src/A.java"]), (rec["state"], rec["files"]))
        n = self.nxt(run)
        self.assertEqual(("build", "factory:builder", ["src/A.java"]), (n["stage"], n["agent"], n["conflicted_files"]))
        self.assertIn("resolve the merge conflicts", n["reason"])
        self.assertEqual("build", self.nxt(run)["stage"], "reroute and next leave an open merge alone")
        (wt / "src" / "A.java").write_text("class A { int mine; int theirs; }\n")
        sh(["git", "add", "-A"], wt)
        sh(["git", "commit", "-q", "--no-edit"], wt)
        r = self.store().run(run)
        self.assertEqual(sorted(["src/A.java", "src/b.txt"]) if False else ["src/A.java"], r.changed_files())
        self.assertEqual("verify", self.nxt(run)["stage"])
        self.f("verify", run)
        self.assertEqual("review", self.nxt(run)["stage"], "a resolved conflict is reviewed again")
        self.assertTrue(board.describe(r)["refresh"]["resolved"])

    def test_open_pr_is_refreshed_only_on_conflict(self):
        self.configure(refresh={"max_behind_commits": 0})
        run, wt = self.to_build()
        self.built(run, wt)
        self.f("pr", run)
        self.upstream("docs/x.md", "x\n")
        self.assertEqual("awaiting_merge", self.nxt(run)["stage"])
        self.upstream("src/b.txt", "theirs\n")
        self.assertEqual("refresh", self.nxt(run)["stage"])

    def test_refresh_refuses_when_not_needed(self):
        run, wt = self.to_build()
        self.built(run, wt)
        p = self.f("refresh", run, ok=False)
        self.assertIn("does not need a refresh", p.stderr)


class Conflicts(Throughput):
    def test_conflicting_branches_are_predicted_and_shown(self):
        a, wa = self.new("first")
        b, wb = self.new("second")
        c, wc = self.new("third")
        self.commit(wa, "src/A.java", "class A { int a; }\n")
        self.commit(wb, "src/A.java", "class A { int b; }\n")
        self.commit(wc, "src/C.java", "class C {}\n")
        rec = json.loads(self.f("conflicts").stdout)
        if not rec["supported"]:
            self.skipTest("git older than 2.38")
        self.assertEqual([(a, b, ["src/A.java"])], [(p["a"], p["b"], p["files"]) for p in rec["pairs"]])
        sys.path.insert(0, str(ROOT / "lib"))
        import dashboard
        snap = dashboard.Snapshots([self.store()]).take()
        runs = {r["id"]: r for r in snap["repos"][0]["runs"]}
        self.assertEqual([{"with": b, "files": ["src/A.java"]}], runs[a]["conflicts"])
        self.assertEqual([], runs[c]["conflicts"])
        # A new commit makes the prediction stale until it is computed again.
        self.commit(wa, "src/A.java", "class A { int b; }\n")
        runs = {r["id"]: r for r in dashboard.Snapshots([self.store()]).take()["repos"][0]["runs"]}
        self.assertEqual([], runs[a]["conflicts"])


class Autopilot(Throughput):
    def setUp(self):
        super().setUp()
        self.bin = Path(self.tmp.name) / "bin"
        self.bin.mkdir()
        self.calls = Path(self.tmp.name) / "claude.log"
        (self.bin / "claude").write_text(f'#!/bin/sh\necho "$@" >> "{self.calls}"\necho started\n')
        (self.bin / "claude").chmod(0o755)
        self.configure(autopilot={"interval_seconds": 60, "stale_seconds": 30, "agent_timeout_seconds": 30})

    def age(self, run):
        """Make the run's launches look a minute old, as if its session had gone quiet."""
        path = self.store().run(run).dir / "events.jsonl"
        old = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - 60))
        lines = [json.loads(l) for l in path.read_text().splitlines()]
        path.write_text("".join(json.dumps({**e, "ts": old} if e["kind"] in ("launched", "relaunched") else e) + "\n"
                                for e in lines))

    def pilot(self, *args, ok=True):
        env = {**os.environ, "PATH": f"{self.bin}{os.pathsep}{os.environ['PATH']}"}
        p = subprocess.run([*CLI, "autopilot", *args], cwd=self.repo, capture_output=True, text=True, env=env)
        if ok and p.returncode != 0:
            raise AssertionError(p.stdout + p.stderr)
        return p

    def epic(self, n=2):
        items = [{"key": f"i{k}", "title": f"item {k}", "description": "d", "depends_on": [], "touches": [f"i{k}/"],
                  "acceptance_criteria": ["ok"]} for k in range(n)]
        e = json.loads(self.f("epic", "new", "--title", "big", stdin="epic").stdout)["epic"]
        self.f("epic", "plan", e, stdin=json.dumps({"items": items}))
        self.human(json.loads(self.f("epic", "show", e).stdout)["approval_command"])
        return e

    def test_dispatches_resumes_and_stalls_only_autopilot_epics(self):
        self.configure(epic={"max_active": 1, "exclusive_paths": [], "hold_on_overlap": False})
        e = self.epic()
        other = self.epic()
        tick = json.loads(self.pilot("--once").stdout)
        self.assertEqual([], tick["actions"], "nothing happens while the autopilot is off for every epic")
        self.assertIn("autopilot on", self.f("epic", "autopilot", e, "on").stdout)
        tick = json.loads(self.pilot("--once").stdout)
        self.assertEqual(1, len(tick["actions"]), tick)
        show = json.loads(self.f("epic", "show", e).stdout)
        self.assertTrue(show["autopilot"])
        self.assertEqual(["active", "ready"], [i["state"] for i in show["items"]], "epic.max_active is respected")
        run = show["items"][0]["run"]
        self.assertEqual(1, len(self.calls.read_text().splitlines()))
        self.assertIn(f"/factory:run {run}", self.calls.read_text())
        self.assertEqual([None, None], [i["run"] for i in json.loads(self.f("epic", "show", other).stdout)["items"]])
        # A fresh launch counts as a live session; after stale_seconds it is resumed.
        self.assertEqual([], json.loads(self.pilot("--once").stdout)["actions"])
        r = self.store().run(run)
        for k in range(3):
            self.age(run)
            tick = json.loads(self.pilot("--once").stdout)
            self.assertEqual([f"{run}: resumed at discovery"], tick["actions"], k)
        n = self.nxt(run)
        self.assertEqual(("stalled", "session", "discovery"), (n["stage"], n["agent"], n["stalled_stage"]))
        self.age(run)
        self.assertEqual([], json.loads(self.pilot("--once").stdout)["actions"], "a run that needs a human is left alone")
        self.human(n["approval_command"])
        self.assertEqual("discovery", self.nxt(run)["stage"])
        # A live session (recent tool use) is never resumed.
        fl.write_json(r.dir / "heartbeat.json", {"ts": fl.now(), "tool": "Read"})
        self.assertEqual([], json.loads(self.pilot("--once").stdout)["actions"])
        status = json.loads(self.pilot("--status").stdout)
        self.assertFalse(status["alive"])
        self.assertTrue(status["last_tick"])
        self.f("epic", "autopilot", e, "off")
        self.assertFalse(json.loads(self.f("epic", "show", e).stdout)["autopilot"])

    def test_one_autopilot_per_repository(self):
        holder = subprocess.Popen(["sleep", "30"])
        try:
            store = self.store()
            store.root.mkdir(parents=True, exist_ok=True)
            fl.write_json(store.root / "autopilot.json", {"pid": holder.pid, "last_tick": fl.now()})
            p = self.pilot("--once", ok=False)
            self.assertEqual(2, p.returncode)
            self.assertIn("already running", p.stderr)
            sys.path.insert(0, str(ROOT / "lib"))
            import dashboard
            pilot = dashboard.Snapshots([store]).take()["repos"][0]["autopilot"]
            self.assertTrue(pilot["alive"])
            self.assertNotIn("age", pilot)
        finally:
            holder.kill()
            holder.wait()

    def test_launch_failure_is_reported(self):
        e = self.epic(1)
        self.f("epic", "autopilot", e, "on")
        (self.bin / "claude").write_text("#!/bin/sh\necho nope >&2\nexit 3\n")
        tick = json.loads(self.pilot("--once").stdout)
        self.assertIn("could not launch: nope", tick["errors"][0])
        run = json.loads(self.f("epic", "show", e).stdout)["items"][0]["run"]
        feed = [x["text"] for x in board.describe(self.store().run(run))["feed"]]
        self.assertTrue(any("could not start a session" in t for t in feed), feed)

    def test_approve_and_epic_skills_hand_runs_to_the_autopilot(self):
        approve = (ROOT / "skills" / "approve" / "SKILL.md").read_text()
        self.assertIn("autopilot resumes it within a minute", approve)
        epic = (ROOT / "skills" / "epic" / "SKILL.md").read_text()
        for word in ("Start autopilot for this epic?", "factory epic autopilot", "factory autopilot --detach"):
            self.assertIn(word, epic)
        run = (ROOT / "skills" / "run" / "SKILL.md").read_text()
        for word in ("review_url", "spec_path", "board_command", "factory refresh"):
            self.assertIn(word, run)


if __name__ == "__main__":
    unittest.main(verbosity=1)
