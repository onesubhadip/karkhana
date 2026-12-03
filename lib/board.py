"""Turns run evidence into what the board shows: column, state, gates, timeline and a readable feed.

Read-only and derived entirely from the same records the state machine uses, so the
board cannot claim an approval that the gates do not recognise.
"""
from __future__ import annotations

import base64
import contextlib
import difflib
import html
import json
import re
from datetime import datetime, timezone
from pathlib import Path

import factorylib as fl

COLUMN = {
    "discovery": "discover", "awaiting_input": "discover",
    "spec": "plan", "plan_review": "plan",
    "awaiting_plan_approval": "approval", "plan_stuck": "approval",
    "ticket": "build", "build": "build", "blocked": "build", "refresh": "build",
    "verify": "review", "review": "review", "fix_stuck": "review", "disputed": "review",
    "pr": "pr", "awaiting_merge": "pr",
    "done": "done", "cancelled": "done",
}
MILESTONES = {"created", "submitted", "plan_review", "approved", "verify", "review", "pr", "feedback",
              "merged", "ticket", "rerouted", "plan_required", "refreshed"}
ROLE = {"code": "Code", "security": "Security", "jvm": "JVM"}
GATE_NAMES = {"awaiting_plan_approval": "the plan", "plan_stuck": "the plan, overriding the reviewer",
              "fix_stuck": "more fix rounds", "awaiting_merge": "the merge", "stalled": "another attempt",
              "disputed": "the builder's position"}
ROLE_STAGE = {"analyst": "discover", "planner": "plan", "plan-reviewer": "plan", "builder": "build",
              "code-reviewer": "review", "security-reviewer": "review", "jvm-reviewer": "review"}
STAGE_RANK = {"discover": 0, "plan": 1, "build": 2, "review": 3}
TOKENS = ("input", "output", "cache_read", "cache_write")
SUBMITTED = {"discovery": "Discovery finished", "answers": "Your answers recorded", "spec": "Spec written",
             "build-report": "Build finished", "pr-summary": "Pull request description written"}


def epoch(ts: str) -> int:
    return int(datetime.strptime(ts, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).timestamp())


def age(ts: str | None) -> float:
    if not ts:
        return float("inf")
    then = datetime.strptime(ts, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    return (datetime.now(timezone.utc) - then).total_seconds()


def activity(run: fl.Run, limit=40) -> list[dict]:
    try:
        lines = (run.dir / "activity.jsonl").read_text(encoding="utf-8").splitlines()
    except FileNotFoundError:
        return []
    lines = lines[-limit:] if limit else lines
    out = []
    for line in lines:
        with contextlib.suppress(json.JSONDecodeError):
            out.append(json.loads(line))
    return out


def rerouted(detail: str) -> tuple[str, str, str] | None:
    """(old lane, new lane, reasons) from a `rerouted` event's detail, as `Run.set_lane` writes it
    ("<old> -> <new>: <reasons>"), or None when the detail does not name a known new lane."""
    lanes, _, reasons = (detail or "").partition(": ")
    old, arrow, new = lanes.partition(" -> ")
    return (old, new, reasons) if arrow and new in fl.LANES else None


def sentence(event: dict) -> tuple[str, str] | None:
    """(tone, text) for a recorded event, or None if the feed should skip it."""
    kind, detail = event["kind"], event.get("detail", "")
    if kind == "created":
        return "info", "Run created"
    if kind == "launched":
        if "could not launch" in detail:
            return "bad", "The autopilot could not start a session: " + detail.split(": ", 1)[-1][:160]
        return "info", "Session started by the autopilot" if detail == "autopilot" else "Session started"
    if kind == "relaunched":
        if "launch failed" in detail:
            return "bad", "The autopilot could not resume the session: " + detail.split("launch failed: ", 1)[-1][:160]
        return "info", "The autopilot resumed the session"
    if kind == "refreshed":
        base, _, rest = detail.partition("; ")
        what = base.replace("merged ", "Merged ", 1).split("@")[0]
        return ("bad" if rest.startswith("conflicts") else "info"), f"{what} into the branch: {rest}" if rest else what
    if kind == "submitted":
        return "info", SUBMITTED.get(detail, detail)
    if kind == "plan_review":
        return ("good", "Plan review passed") if detail.startswith("approve") else ("bad", "Plan sent back")
    if kind == "approved":
        stage = detail.split(" ", 1)[0]
        return "you", f"You approved {GATE_NAMES.get(stage, stage)}"
    if kind == "verify":
        return ("good", "Build checks passed") if detail.startswith("passed") else ("bad", "Build checks failed")
    if kind == "review":
        who, _, rest = detail.partition(": ")
        who = ROLE.get(who, who)
        return ("good", f"{who} review passed") if rest.startswith("approve") else ("bad", f"{who} review asked for changes")
    if kind == "pr":
        return "info", "Pull request " + detail.split(":", 1)[0]
    if kind == "ticket":
        return ("info", f"Ticket {detail}") if not detail.startswith("skipped") else ("bad", "Ticket skipped")
    if kind == "ticket_moved":
        return "info", f"Ticket moved: {detail}"
    if kind == "ticket_error":
        return "bad", f"Ticket problem: {detail[:140]}"
    if kind == "feedback":
        return "you", "You gave feedback"
    if kind == "merged":
        return "good", "Merged"
    if kind == "cancelled":
        return "bad", "Cancelled" + (f": {detail}" if detail else "")
    if kind == "agent_started":
        return "info", agent_name(detail) + " started"
    if kind == "rerouted":
        moved = rerouted(detail)
        if moved:
            return "info", f"Moved to the {moved[1]} lane" + (f": {moved[2][:200]}" if moved[2] else "")
        return "info", f"Lane changed: {detail[:200]}" if detail else "Lane changed"
    if kind == "plan_required":
        return "info", (f"Follow-up too large to skip the plan gates ({detail[:200]}); "
                        "sent to the planner, plan review and your approval")
    return None


def agent_name(agent: str) -> str:
    return agent.split(":", 1)[-1].replace("-", " ").capitalize().replace("Jvm", "JVM")


def feed(run: fl.Run) -> list[dict]:
    out = []
    for e in run.events(limit=80):
        s = sentence(e)
        if s:
            out.append({"ts": e["ts"], "tone": s[0], "text": s[1]})
    out += [{"ts": a["ts"], "tone": "tool", "text": f"{a['who']}: {a['text']}"} for a in activity(run)]
    return sorted(out, key=lambda x: x["ts"])[-70:]


def timeline(run: fl.Run, events: list[dict], column: str, questions: bool) -> list[dict]:
    """Which column the run sat in, and for how long, replayed from its events."""
    cfg = run.store.config()
    segs: list[dict] = []
    # A run that started without the plan stages (quick lane, or a follow-up with its inherited
    # spec) is first drawn in build, where next() put it. Its lane at creation is the old side of
    # its first lane change, if it ever changed lanes.
    moves = [m for m in (rerouted(e.get("detail", "")) for e in events if e["kind"] == "rerouted") if m]
    first_lane = next((m[0] for m in moves if m[0] in fl.LANES), run.lane)
    start = "build" if first_lane == "quick" or (run.follow_up and run.meta.get("inherited_spec")) else "discover"

    def enter(col, ts):
        if segs and segs[-1]["column"] == col:
            return
        if segs:
            segs[-1]["end"] = ts
        segs.append({"column": col, "start": ts, "end": None})

    for e in events:
        k, d, ts = e["kind"], e.get("detail", ""), e["ts"]
        if k == "created":
            enter(start, ts)
        elif k == "rerouted":
            moved = rerouted(d)
            if moved:
                enter("build" if moved[1] == "quick" else "discover", ts)
        elif k == "submitted":
            enter({"discovery": "discover" if questions else "plan", "answers": "plan", "spec": "plan",
                   "build-report": "review"}.get(d, segs[-1]["column"] if segs else "discover"), ts)
        elif k == "plan_review":
            enter(("approval" if cfg["require_plan_approval"] else "build") if d.startswith("approve") else "plan", ts)
        elif k == "approved":
            stage = d.split(" ", 1)[0]
            if stage in ("awaiting_plan_approval", "plan_stuck"):
                enter("build", ts)
            elif stage == "awaiting_merge":
                enter("done", ts)
        elif k == "agent_started" and d == "factory:builder":
            enter("build", ts)
        elif k == "agent_started" and d == "factory:planner":
            enter("plan", ts)
        elif k == "plan_required":
            enter("plan", ts)
        elif k == "verify":
            enter("review" if d.startswith("passed") else "build", ts)
        elif k == "pr":
            enter("pr", ts)
        elif k == "feedback":
            enter("plan" if d.startswith("plan") else "build", ts)
        elif k in ("merged", "cancelled"):
            enter("done", ts)
    if segs and segs[-1]["column"] != column:
        enter(column, fl.now())
    if segs and segs[-1]["column"] == "done" and segs[-1]["end"] is None:
        segs[-1]["end"] = segs[-1]["start"]
    return segs


def models(run: fl.Run) -> dict:
    """Role -> {declared, effort, actual} of the latest attempt of each agent role, from models.json."""
    out: dict[str, dict] = {}
    raw = fl.read_json(run.dir / "models.json", {})
    if not isinstance(raw, dict):
        return out
    rows = [m for m in raw.values() if isinstance(m, dict) and isinstance(m.get("role"), str)]
    for m in sorted(rows, key=lambda m: str(m.get("started") or "")):
        out[m["role"]] = {k: m.get(k) if isinstance(m.get(k), str) else None for k in ("declared", "effort", "actual")}
    return out


def usage(run: fl.Run) -> list[dict]:
    """Token records written by the SubagentStop hook. A resumed agent reports cumulative totals,
    so the last record of an agent id replaces the earlier ones (keeping its first position)."""
    try:
        lines = (run.dir / "usage.jsonl").read_text(encoding="utf-8", errors="replace").splitlines()
    except FileNotFoundError:
        return []
    out: list[dict] = []
    where: dict[str, int] = {}
    for line in lines:
        try:
            r = json.loads(line)
            rec = {"ts": str(r["ts"]), "agent": str(r["agent"]), "agent_id": r.get("agent_id"),
                   "partial": bool(r.get("partial")), **{k: int(r.get(k) or 0) for k in TOKENS},
                   "model": r["model"][:80] if isinstance(r.get("model"), str) and r["model"] else None}
            epoch(rec["ts"])
        except (ValueError, TypeError, KeyError, AttributeError, OverflowError):
            continue
        key = rec["agent_id"]
        if isinstance(key, str) and key in where:
            out[where[key]] = rec
            continue
        if isinstance(key, str) and key:
            where[key] = len(out)
        out.append(rec)
    return out


def own_activity(acts: list | None) -> dict[str, list[int]]:
    """Activity epochs grouped by who logged them; entries without a string who or a valid ts are ignored."""
    out: dict[str, list[int]] = {}
    for a in acts or []:
        if not (isinstance(a, dict) and isinstance(a.get("who"), str) and isinstance(a.get("ts"), str)):
            continue
        try:
            out.setdefault(a["who"], []).append(epoch(a["ts"]))
        except ValueError:
            continue
    return {who: sorted(ts) for who, ts in out.items()}


def last_own(times: list[int], start: int, until: int | None) -> int | None:
    """Latest of an agent's own activity times within [start, until], or None."""
    return max((t for t in times if t >= start and (until is None or t <= until)), default=None)


def agent_intervals(events: list[dict], last_activity: str | None,
                    acts: list | None = None) -> list[tuple[str, int, int]]:
    """(role, start, end) in epoch seconds for each agent attempt, replayed from start/finish events.
    One run never has two agents of the same type at once, so starts and finishes pair by type.
    An attempt never finished (killed, still running, or closed by a restart of its role) ends at
    its own last logged activity in `acts`, or, with none, at the restart or the run's last activity."""
    own = own_activity(acts)
    open_: dict[str, int] = {}
    out: list[tuple[str, int, int]] = []
    for e in events:
        kind = e.get("kind")
        if kind not in ("agent_started", "agent_finished"):
            continue
        try:
            t = epoch(e["ts"])
        except (ValueError, TypeError, KeyError):
            continue
        role = str(e.get("detail", "")).split(":", 1)[-1]
        if kind == "agent_started":
            if role in open_:                  # restarted: the earlier attempt ends at its last activity, or now
                start = open_[role]
                last = last_own(own.get(role, []), start, t)
                out.append((role, start, last if last is not None else max(start, t)))
            open_[role] = t
        elif role in open_:
            start = open_.pop(role)
            out.append((role, start, max(start, t)))
    try:
        end = epoch(last_activity) if last_activity else None
    except ValueError:
        end = None
    for role, start in open_.items():
        last = last_own(own.get(role, []), start, end)
        out.append((role, start, last if last is not None else max(start, end if end is not None else start)))
    return sorted(out, key=lambda x: (x[1], x[2]))


def union_seconds(intervals: list[tuple[str, int, int]]) -> int:
    total, cur = 0, None
    for _, start, end in sorted(intervals, key=lambda x: x[1]):
        if cur and start <= cur[1]:
            cur[1] = max(cur[1], end)
            continue
        if cur:
            total += cur[1] - cur[0]
        cur = [start, end]
    return total + (cur[1] - cur[0] if cur else 0)


def spend(run: fl.Run, events: list[dict], s: dict) -> dict:
    """Agent time and tokens. Fixed between file changes: elapsed time is left to the client."""
    intervals = agent_intervals(events, s.get("last_activity"), activity(run, None))
    records = usage(run)
    roles: dict[str, dict] = {}
    first: dict[str, int] = {}

    def role(name: str, at: int) -> dict:
        first[name] = min(first.get(name, at), at)
        return roles.setdefault(name, {"role": name, "stage": ROLE_STAGE.get(name), "runs": 0, "seconds": 0,
                                       "tokens": None})

    for name, start, end in intervals:
        r = role(name, start)
        r["runs"] += 1
        r["seconds"] += end - start
    by_model: dict[str, dict] = {}
    for rec in records:
        r = role(rec["agent"].split(":", 1)[-1], epoch(rec["ts"]))
        r["tokens"] = {k: (r["tokens"] or {}).get(k, 0) + rec[k] for k in TOKENS}
        if rec["model"]:
            r["model"] = rec["model"]
            m = by_model.setdefault(rec["model"], {"model": rec["model"], **{k: 0 for k in TOKENS}})
            for k in TOKENS:
                m[k] += rec[k]
    for r in roles.values():
        r.setdefault("model", None)
    tokens = None
    if records:
        tokens = {k: sum(rec[k] for rec in records) for k in TOKENS}
        tokens.update(agents=len(records), partial=any(rec["partial"] for rec in records))
    order = sorted(roles, key=lambda n: (STAGE_RANK.get(roles[n]["stage"], len(STAGE_RANK)), first[n]))
    return {"started": s.get("created"),
            "ended": (s.get("pr") or {}).get("merged") or run.meta.get("cancelled"),
            "agent_seconds": union_seconds(intervals),
            "tokens": tokens,
            "roles": [roles[n] for n in order],
            "by_model": sorted(by_model.values(), key=lambda m: -(m["input"] + m["output"]))}


def gates(run: fl.Run, s: dict) -> list[dict]:
    cfg = run.store.config()
    stage, active = s["stage"], set(s["active_agents"])
    spec = run.spec_hash()
    human = next((a for a in reversed(run.approvals(("awaiting_plan_approval", "plan_stuck"))) if a["key"] == spec),
                 None) if spec else None
    reviews = [v for v in run.data("plan-reviews.json", []) if v["spec_hash"] == spec]
    last = reviews[-1] if reviews else None
    # The same predicate as skip_plan in Run.next(), so the board skips exactly the gates next() skips.
    quick = run.lane == "quick"
    inherited = not quick and run.plan_inherited(spec)
    # Bound like next(): to the intake in the quick lane, to the spec otherwise.
    key = run.build_key()
    build = run.data("build.json") or {}
    built = bool(key) and build.get("key", build.get("spec_hash")) == key
    pr = s["pr"] or {}
    out = []

    def gate(key, label, by, state, at=None, note=""):
        out.append({"key": key, "label": label, "by": by, "state": state, "at": at, "note": note})

    if quick:
        gate("plan_review", "Plan review", "agent", "skipped",
             note="Quick lane: the intake is the spec, so there is no plan to review")
    elif inherited:
        gate("plan_review", "Plan review", "agent", "inherited",
             note=f"Inherited from run {run.follow_up}, where this spec was approved")
    elif last and last["verdict"] == "approve":
        gate("plan_review", "Plan review", "agent", "passed", last["ts"], last["summary"])
    elif last and human:
        gate("plan_review", "Plan review", "agent", "overridden", last["ts"], "Rejected, then overridden by you")
    elif last:
        gate("plan_review", "Plan review", "agent", "failed", last["ts"], last["summary"])
    else:
        gate("plan_review", "Plan review", "agent", "running" if "plan-reviewer" in active else "pending")

    if quick:
        gate("plan_approval", "Your approval", "you", "skipped", note="Quick lane: there is no plan to approve")
    elif inherited:
        gate("plan_approval", "Your approval", "you", "inherited",
             note=f"Inherited from run {run.follow_up}, where this spec was approved")
    elif human:
        gate("plan_approval", "Your approval", "you", "passed", human["ts"], "You approved this version of the spec")
    elif stage in ("awaiting_plan_approval", "plan_stuck"):
        gate("plan_approval", "Your approval", "you", "waiting", note="Waiting for you")
    elif not cfg["require_plan_approval"]:
        gate("plan_approval", "Your approval", "you", "skipped", note="Turned off in configuration")
    else:
        gate("plan_approval", "Your approval", "you", "pending")

    if cfg["tracker"]["provider"] != "none":
        t = run.data("ticket.json")
        if t and t.get("key"):
            gate("ticket", "Ticket", "check", "passed", t.get("ts"), f"{t['key']} {'linked' if t.get('linked') else 'created'}")
        elif t:
            gate("ticket", "Ticket", "check", "skipped", t.get("ts"), t.get("error", ""))
        elif stage == "ticket" and any(e["kind"] == "ticket_error" for e in run.events(limit=5)):
            gate("ticket", "Ticket", "check", "failed", note="The tracker refused or could not be reached")
        else:
            gate("ticket", "Ticket", "check", "pending")

    rec = s["verify"] if built else None
    if s["verifying"] and s["verifying"].get("queued"):
        slots = s["verifying"].get("slots")
        gate("verify", "Build checks", "check", "pending", s["verifying"].get("since"),
             f"Queued for verify: all {slots} verify slots are busy" if slots else "Queued for verify")
    elif s["verifying"]:
        gate("verify", "Build checks", "check", "running", s["verifying"]["since"], s["verifying"].get("cmd", ""))
    elif rec:
        gate("verify", "Build checks", "check", "passed" if rec["passed"] else "failed", rec["ts"],
             ", ".join(f"{r['cmd']} exit {r['exit']}" for r in rec["results"]))
    else:
        gate("verify", "Build checks", "check", "pending")

    triage = s["triage"] if built else None
    head = s["next"].get("gate_key") if stage == "disputed" else None
    not_needed = {"jvm": "Not needed: no performance signals in the diff",
                  "security": "Not needed: no security signals in the diff"}
    for key, label in (("code", "Code"), ("security", "Security"), ("jvm", "JVM")):
        v = s["reviews"].get(key) if built else None
        if v and v["verdict"] != "approve" and head is None and run.approvals("disputed", v["sha"]):
            gate(key, label, "agent", "overridden", v["ts"], "Asked for changes; you accepted the builder's reasoning")
        elif v:
            gate(key, label, "agent", "passed" if v["verdict"] == "approve" else "failed", v["ts"], v["summary"])
        elif f"{key}-reviewer" in active:
            gate(key, label, "agent", "running")
        elif triage and key not in triage["required"]:
            gate(key, label, "agent", "skipped", note=not_needed.get(key, "Not needed"))
        else:
            gate(key, label, "agent", "pending")

    if pr.get("merged"):
        gate("merge", "Merge", "you", "passed", pr["merged"], "Merged")
    elif stage == "awaiting_merge":
        gate("merge", "Merge", "you", "waiting", pr.get("updated"), "Pull request needs human review")
    else:
        gate("merge", "Merge", "you", "pending")
    return out


def criteria(run: fl.Run, s: dict) -> list[dict]:
    code = s["reviews"].get("code") or {}
    found = {c["criterion"]: c for c in code.get("criteria", [])}
    return [{"text": c, "status": (found.get(c) or {}).get("status"), "evidence": (found.get(c) or {}).get("evidence")}
            for c in run.acceptance()]


def describe(run: fl.Run) -> dict:
    s = run.summary()
    beat = fl.read_json(run.dir / "heartbeat.json") or {}
    verifying = fl.read_json(run.dir / "verifying.json")
    if isinstance(verifying, dict) and isinstance(verifying.get("pid"), int) and not fl.pid_alive(verifying["pid"]):
        verifying = None                # its process was killed before it could clear the marker
    s["verifying"] = verifying
    stage = s["stage"]
    events = run.events()
    milestones = [e for e in events if e["kind"] in MILESTONES]
    s["since"] = (milestones[-1] if milestones else {"ts": s["created"]})["ts"]
    acts = activity(run)
    s["doing"] = acts[-1] if acts else None

    if stage in ("done", "cancelled"):
        state = stage
    elif stage in ("blocked", "plan_stuck", "fix_stuck", "stalled", "disputed"):
        state = "stuck"
    elif s["needs_human"]:
        state = "you"
    elif verifying or age(beat.get("ts")) < 120 or (s["active_agents"] and age(s["last_activity"]) < 900):
        state = "working"
    elif all(e["kind"] in ("created", "launched") for e in events):
        state = "queued"
    else:
        state = "idle"
    s["state"] = state
    if state not in ("working", "you"):
        s["active_agents"] = []         # a killed session leaves entries behind
    column = COLUMN.get(stage) or COLUMN.get(s["next"].get("stalled_stage"), "build")
    s["column"] = column
    s["gates"] = gates(run, s)
    plan_rounds = {v["spec_hash"] for v in run.data("plan-reviews.json", []) if v["verdict"] != "approve"}
    s["rework"] = {"plan": len(plan_rounds), "fix": len(run.failed_shas())}
    s["feed"] = feed(run)
    s["acceptance"] = run.acceptance()
    s["criteria"] = criteria(run, s)
    s["timeline"] = timeline(run, events, column, bool(run.data("questions.json")))
    s["merged_at"] = (s["pr"] or {}).get("merged")
    s["spend"] = spend(run, events, s)
    s["models"] = models(run)
    s["autopilot"] = run.autopilot
    s["refresh"] = refresh_state(run, s.get("head"))
    links = run.review_links()
    s["spec_path"], s["review_url"] = links["spec_path"], links["review_url"]
    s.pop("events", None)
    return s


def refresh_state(run: fl.Run, head: str | None) -> dict | None:
    """The last `factory refresh` of the run, with `resolved` once its conflicts were committed."""
    rec = run.data("refresh.json")
    if not isinstance(rec, dict) or rec.get("state") not in ("conflict", "clean", "carried"):
        return None
    out = {k: rec.get(k) for k in ("state", "files", "upstream", "ts")}
    out["resolved"] = rec["state"] != "conflict" or bool(head and head != rec.get("old_head"))
    return out


# --------------------------------------------------------------------------- plan review page
PLAN_GATES = ("awaiting_plan_approval", "plan_stuck")
MERMAID = re.compile(r"^\s*(`{3,}|~{3,})\s*mermaid\b", re.M | re.I)


def section(markdown: str | None, pattern: str) -> str | None:
    """The body under the first heading matching `pattern` (case-insensitive), up to the next heading
    of the same or a higher level."""
    if not markdown:
        return None
    lines = markdown.splitlines()
    for i, line in enumerate(lines):
        m = re.match(r"^(#{1,6})\s+(.+?)\s*#*\s*$", line)
        if m and re.search(pattern, m.group(2), re.I):
            level = len(m.group(1))
            end = next((j for j in range(i + 1, len(lines))
                        if (h := re.match(r"^(#{1,6})\s", lines[j])) and len(h.group(1)) <= level), len(lines))
            body = "\n".join(lines[i + 1:end]).strip()
            return body or None
    return None


def spec_diff(old: str, new: str) -> list[dict]:
    """A unified diff of two spec versions as {op, text} rows: hunk, context, add, del."""
    rows = []
    for line in list(difflib.unified_diff(old.splitlines(), new.splitlines(), lineterm="", n=3))[2:]:
        op = {"@": "hunk", "+": "add", "-": "del"}.get(line[:1], "context")
        rows.append({"op": op, "text": line if op == "hunk" else line[1:]})
    return rows


def review(run: fl.Run) -> dict:
    """Everything a human needs to decide on a plan, for the board's plan review page and for
    `factory show <run> spec --html`. Read-only."""
    n = run.next()
    quick = run.lane == "quick"
    spec, intake = run.text("spec.md"), run.text("intake.md") or ""
    plan = run.data("plan.json", {}) or {}
    spec_hash = run.spec_hash()
    versions = sorted((int(m.group(1)) for p in run.art.glob("spec.v*.md")
                       if (m := re.fullmatch(r"spec\.v(\d+)\.md", p.name))))
    version = versions[-1] if versions and spec is not None and run.text(f"spec.v{versions[-1]}.md") == spec else None
    previous = None
    if version and version - 1 in versions:
        previous = {"version": version - 1, "diff": spec_diff(run.text(f"spec.v{version - 1}.md") or "", spec)}
    reviews = run.data("plan-reviews.json", []) or []
    mine = [v for v in reviews if v.get("spec_hash") == spec_hash]
    last = mine[-1] if mine else (reviews[-1] if reviews else None)
    plan_review = None
    if last:
        plan_review = {**{k: last.get(k) for k in ("verdict", "summary", "findings", "ts")},
                       "current": bool(mine), "rounds": len({v.get("spec_hash") for v in reviews})}
    feedback = [{"target": f["target"], "text": f["text"], "ts": f.get("ts"),
                 "open": f["key"] == spec_hash} for f in run.data("feedback.json", []) or [] if f.get("target") == "plan"]
    ticket = run.data("ticket.json") or ({"key": run.meta["ticket"]} if run.meta.get("ticket") else None)
    try:
        questions = run.questions()
    except fl.FactoryError:
        questions = []
    goal = section(spec, r"^goals?\b") if spec else None
    if quick and not goal:
        # The quick lane's intake is the spec: its description is everything before the criteria.
        goal = re.split(r"^#{1,6}\s+acceptance criteria", intake, flags=re.M | re.I)[0].strip() or None
    links = run.review_links()
    return {
        "run": run.id, "title": run.meta["title"], "lane": run.lane, "stage": n["stage"],
        "needs_human": bool(n.get("needs_human")),
        "ticket": {"key": ticket.get("key"), "url": ticket.get("url")} if ticket and ticket.get("key") else None,
        "epic": run.meta.get("epic"), "item": run.meta.get("item"), "follow_up": run.follow_up,
        "goal": goal, "touches": [] if quick else list(plan.get("touched_paths") or []),
        "acceptance": run.acceptance(),
        "spec": {"text": spec, "hash": spec_hash[:8] if spec_hash else None, "version": version,
                 "path": links["spec_path"]},
        "intake": intake, "previous": previous, "plan_review": plan_review,
        "discovery": {"text": run.text("discovery.md"), "questions": questions, "answers": run.text("answers.md")},
        "feedback": feedback,
        "approval_command": n.get("approval_command") if n["stage"] in PLAN_GATES else None,
        "gate": n["stage"] if n["stage"] in PLAN_GATES else None,
        "feedback_command": f"/factory:feedback {run.id} plan ",
        "has_diagrams": bool(MERMAID.search(spec or "")),
        "review_url": links["review_url"],
    }


def _inline(text: str) -> str:
    """Script text safe inside <script>: no closing tag or comment opener can end it early."""
    return text.replace("</", "<\\/").replace("<!--", "<\\!--")


def review_html(run: fl.Run) -> str:
    """One self-contained HTML page of the plan review: the board's stylesheet and renderer inlined,
    Mermaid too when the spec has diagrams, and no network access."""
    web = Path(__file__).with_name("web")
    data = review(run)
    scripts = [(web / "vendor" / "preact-htm.js").read_text(encoding="utf-8")]
    mermaid = web / "vendor" / "mermaid.min.js"
    if data["has_diagrams"] and mermaid.exists():
        scripts.append(mermaid.read_text(encoding="utf-8"))
    payload = json.dumps(data, ensure_ascii=True).replace("<", "\\u003c")
    scripts += [f"window.FACTORY_REVIEW = {payload};", (web / "review.js").read_text(encoding="utf-8")]
    title = html.escape(f"Plan review: {data['title']}")
    css = (web / "app.css").read_text(encoding="utf-8")
    for w in (400, 500, 600):
        font = web / "vendor" / f"plex-{w}.woff2"
        if font.exists():
            data_uri = "data:font/woff2;base64," + base64.b64encode(font.read_bytes()).decode()
            css = css.replace(f"/fonts/plex-{w}.woff2", data_uri)
    css = css.replace("</", "<\\/")
    return "\n".join([
        "<!doctype html>", '<html lang="en">', "<head>", '<meta charset="utf-8">',
        '<meta name="viewport" content="width=device-width, initial-scale=1">',
        '<meta name="color-scheme" content="dark light">', f"<title>{title}</title>",
        f"<style>{css}</style>", "</head>", "<body>", '<div id="app"></div>',
        *[f"<script>{_inline(s)}</script>" for s in scripts], "</body>", "</html>", ""])
