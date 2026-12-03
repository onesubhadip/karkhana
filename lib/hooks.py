"""Claude Code hooks: guard rails, human approval capture and dashboard heartbeat.

These stop honest mistakes and an over-eager agent. They match command text, so they
are not a security boundary: keep branch protection and required human review on.
"""
from __future__ import annotations

import json
import re
import sys
import tempfile
import time
from pathlib import Path

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent))
import factorylib as fl  # noqa: E402

APPROVE = re.compile(r"^\s*/factory:approve\s+([a-z0-9-]+)\s+([0-9a-f]{8})\s*$")
CMD = r"(?:^|[;&|(\n]\s*|[\s/\"'])factory[\"']?\s+"
# Heredoc bodies are data (a spec or a finding may mention "git push"), not commands.
HEREDOC = re.compile(r"<<-?\s*(['\"]?)(\w+)\1([^\n]*)\n.*?^\s*\2\s*$", re.S | re.M)


def deny(reason: str):
    print(f"factory guard: {reason}", file=sys.stderr)
    sys.exit(2)


def command_text(cmd: str) -> str:
    return HEREDOC.sub(r"<<\2\3", cmd)


def guard(ev: dict, store: fl.Store):
    tool = ev.get("tool_name", "")
    inp = ev.get("tool_input") or {}
    agent = ev.get("agent_type") or ""
    ours = agent.startswith("factory:")
    role = agent.split(":", 1)[1] if ours else None
    run = store.run_for_worktree()
    inside = run is not None

    if tool in ("CronCreate", "ScheduleWakeup", "SendMessage", "RemoteTrigger"):
        if "factory:approve" in json.dumps(inp):
            deny("only the human may send an approval")
        return

    if tool in ("Write", "Edit", "NotebookEdit"):
        target = inp.get("file_path") or inp.get("notebook_path") or ""
        if not target:
            return
        p = Path(target)
        p = (p if p.is_absolute() else Path(ev.get("cwd", ".")) / p).resolve()
        if p == store.root or store.root in p.parents:
            deny("the factory store is written only by the factory CLI")
        configs = {(store.main / fl.CONFIG_PATH).resolve()}
        if inside:
            configs.add((run.wt / fl.CONFIG_PATH).resolve())
        if (inside or ours) and p in configs:
            deny("a factory run may not change the factory configuration")
        scratch = (store.worktree / fl.WORK_DIR).resolve()
        if ours and role != "builder" and scratch not in p.parents:
            deny(f"{role} is read-only; write only under {fl.WORK_DIR}/")
        if ours and role == "builder" and inside:
            home = run.wt.resolve()
            temps = {Path(tempfile.gettempdir()).resolve(), Path("/tmp").resolve()}
            in_home = p == home or home in p.parents
            in_repo = store.main.resolve() in p.parents
            if not in_home and (in_repo or not temps & set(p.parents)):
                deny(f"the builder works only inside its worktree {home}")
        if inside and not ours and scratch not in p.parents:
            deny("the orchestrator does not write code or documents; start the agent `factory next` names. "
                 f"Scratch files go under {fl.WORK_DIR}/")
        return

    if tool != "Bash":
        return
    cmd = command_text(inp.get("command", ""))
    if re.search(r"factory:approve", cmd) or re.search(CMD + r"approve\b", cmd):
        deny("approval is a human action. Show the user the approval command and stop")
    if re.search(r"\.git[/\\]+factory\b", cmd):
        deny("do not touch the factory store directly; use `factory show`")
    for m in re.finditer(CMD + r"review\s+\S+\s+(\w+)", cmd):
        if role != f"{m.group(1)}-reviewer":
            deny(f"only factory:{m.group(1)}-reviewer may submit the {m.group(1)} review")
    if re.search(CMD + r"plan-review\b", cmd) and role != "plan-reviewer":
        deny("only factory:plan-reviewer may submit a plan review")
    if inside or ours:
        git_cmd = r"\bgit\b(?:\s+-[cC]\s+\S+|\s+--\S+)*\s+"
        if re.search(git_cmd + r"push\b", cmd):
            deny("pushing happens only through `factory pr`, after all gates pass")
        if re.search(r"\bgh\s+pr\s+(create|merge|review|ready)\b|\bgh\s+api\b", cmd):
            deny("pull requests are opened by `factory pr`; merging and approving are human actions")
    if ours and re.search(r"factory\.json", cmd) and re.search(r"(>|\btee\b|\bsed\s+-i|\bmv\b|\bcp\b|\brm\b)", cmd):
        deny("a factory run may not change the factory configuration")
    if ours and role != "builder":
        if re.search(r"\bgit\b(?:\s+-[cC]\s+\S+)*\s+(add|commit|reset|checkout|switch|restore|rebase|merge|stash|clean|apply)\b", cmd):
            deny(f"{role} must not change the repository")
    if ours and role == "builder":
        if re.search(r"\bgit\b(?:\s+-[cC]\s+\S+)*\s+(rebase|filter-branch|filter-repo)\b|--amend\b", cmd):
            deny("never rewrite history: reviews are bound to commits and an open PR cannot take a force push. "
                 "Add a new commit instead")


def prompt(ev: dict, store: fl.Store):
    m = APPROVE.match(ev.get("prompt", ""))
    if not m:
        return
    try:
        stage = fl.approve_any(store, m.group(1), m.group(2), "claude-code prompt")
    except fl.FactoryError as e:
        print(json.dumps({"decision": "block", "reason": f"factory: {e}"}))
        return
    print(json.dumps({"hookSpecificOutput": {
        "hookEventName": "UserPromptSubmit",
        "additionalContext": f"factory: human approval recorded for {m.group(1)} ({stage}).",
    }}))


def describe(ev: dict) -> str | None:
    """A short, safe line for the live feed. Never raw commands: they can carry secrets."""
    tool, inp = ev.get("tool_name", ""), ev.get("tool_input") or {}
    path = inp.get("file_path") or inp.get("notebook_path")
    name = Path(path).name if path else ""
    if tool in ("Edit", "Write", "NotebookEdit"):
        return f"edited {name}"
    if tool == "Read":
        return f"read {name}"
    if tool in ("Grep", "Glob"):
        return "searched the code"
    if tool == "Bash":
        if inp.get("description"):
            return str(inp["description"])[:90]
        # First word that is not a VAR=value prefix, and nothing after it.
        word = next((w for w in str(inp.get("command", "")).split() if "=" not in w), "")
        return f"ran {Path(word).name[:40]}" if word else None
    return None


def log_activity(store: fl.Store, run: fl.Run, who: str, text: str):
    path = run.dir / "activity.jsonl"
    with store.lock(f"activity-{run.id}"):
        if path.exists() and path.stat().st_size > 200_000:
            fl.write_text(path, "\n".join(path.read_text(encoding="utf-8").splitlines()[-200:]) + "\n")
        with path.open("a", encoding="utf-8") as f:
            f.write(json.dumps({"ts": fl.now(), "who": who, "text": text}) + "\n")


USAGE_FIELDS = (("input", "input_tokens"), ("output", "output_tokens"),
                ("cache_read", "cache_read_input_tokens"), ("cache_write", "cache_creation_input_tokens"))


def transcript_for(ev: dict) -> Path | None:
    """The finished subagent's own transcript: given directly, or beside its session's transcript."""
    given = ev.get("agent_transcript_path")
    if given and Path(given).is_file():
        return Path(given)
    session, agent_id = ev.get("transcript_path"), ev.get("agent_id")
    if session and agent_id:
        p = Path(session).with_suffix("") / "subagents" / f"agent-{agent_id}.jsonl"
        if p.is_file():
            return p
    return None


def read_usage(path: Path, budget: float = 5.0) -> dict | None:
    """Token totals of a transcript. Claude Code writes one line per content block, each carrying the
    whole message's usage, so every message id is counted once. Only numbers leave this function."""
    amount = lambda v: v if isinstance(v, int) and not isinstance(v, bool) and v > 0 else 0  # noqa: E731
    deadline = time.monotonic() + budget
    seen: dict[tuple, dict] = {}
    partial = False
    with path.open(encoding="utf-8", errors="replace") as f:
        for n, line in enumerate(f):
            if time.monotonic() > deadline:
                partial = True
                break
            if '"usage"' not in line:
                continue
            try:
                rec = json.loads(line)
            except ValueError:
                continue
            msg = rec.get("message") if isinstance(rec, dict) and rec.get("type") == "assistant" else None
            if not isinstance(msg, dict) or not isinstance(msg.get("usage"), dict):
                continue
            seen[("id", str(msg["id"])) if msg.get("id") else ("line", n)] = msg["usage"]
    if not seen:
        return None
    out = {name: sum(amount(u.get(key)) for u in seen.values()) for name, key in USAGE_FIELDS}
    out["messages"] = len(seen)
    if partial:
        out["partial"] = True
    return out


def record_usage(run: fl.Run, ev: dict):
    path = transcript_for(ev)
    totals = read_usage(path) if path else None
    if not totals:
        return                        # nothing recorded reads as "not recorded", never as zero
    rec = {"ts": fl.now(), "agent": ev.get("agent_type"),
           "agent_id": str(ev["agent_id"]) if ev.get("agent_id") else None, **totals}
    # One short line per write with O_APPEND, like Run.event.
    with (run.dir / "usage.jsonl").open("a", encoding="utf-8") as f:
        f.write(json.dumps(rec) + "\n")


def track(ev: dict, store: fl.Store):
    run = store.run_for_worktree()
    if not run:
        return
    kind, agent = ev.get("hook_event_name"), ev.get("agent_type") or ""
    fl.write_json(run.dir / "heartbeat.json", {"ts": fl.now(), "tool": ev.get("tool_name")})
    if kind == "PostToolUse":
        line = describe(ev)
        if line:
            log_activity(store, run, agent.split(":", 1)[-1] or "orchestrator", line)
    if kind in ("SubagentStart", "SubagentStop") and agent.startswith("factory:"):
        with store.lock(f"active-{run.id}"):
            active = fl.read_json(run.dir / "active.json", {})
            key = ev.get("agent_id") or agent
            if kind == "SubagentStart":
                active[key] = agent.split(":", 1)[1]
            else:
                active.pop(key, None)
            fl.write_json(run.dir / "active.json", active)
        run.event("agent_started" if kind == "SubagentStart" else "agent_finished", agent)
        if kind == "SubagentStop":
            try:
                record_usage(run, ev)
            except Exception:
                pass                  # token figures are a nice-to-have; never fail the hook for them


def main() -> int:
    mode = sys.argv[1] if len(sys.argv) > 1 else ""
    try:
        ev = json.load(sys.stdin)
        store = fl.Store(ev.get("cwd"))
    except Exception:
        return 0                      # not a git repository: nothing for us to guard
    if mode != "prompt" and not store.root.exists():
        return 0                      # factory never used in this repository
    try:
        {"guard": guard, "prompt": prompt, "track": track}[mode](ev, store)
    except SystemExit:
        raise
    except Exception as e:            # a broken guard must fail closed inside a factory
        print(f"factory hook error: {e}", file=sys.stderr)
        return 2 if mode == "guard" else 0
    return 0


if __name__ == "__main__":
    sys.exit(main())
