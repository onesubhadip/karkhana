"""Issue tracker integration: one ticket per run, linked to its PR, moved along as the run moves.

Providers:
  jira     Jira Cloud (REST v3, email + API token) or Data Center (REST v2, personal access token).
           Credentials come from environment variables only, never from the config file.
  command  Your own scripts, for any other tracker.

Creating the ticket is a gate when `tracker.required` is true: the run waits until it exists.
Comments and transitions afterwards are best effort; a failure is recorded, never fatal.
"""
from __future__ import annotations

import base64
import json
import os
import re
import subprocess
import urllib.error
import urllib.request

import factorylib as fl

URL = re.compile(r"(https?://[^\s)>\]]+)")


# --------------------------------------------------------------------------- markdown -> Jira
def _inline(text: str) -> list[dict]:
    """Text nodes for one line, with bare links and `code` marked. Never empty strings."""
    out = []
    for part in re.split(r"(`[^`]+`|https?://[^\s)>\]]+)", text):
        if not part:
            continue
        if part.startswith("`") and part.endswith("`") and len(part) > 2:
            out.append({"type": "text", "text": part[1:-1], "marks": [{"type": "code"}]})
        elif URL.fullmatch(part):
            out.append({"type": "text", "text": part, "marks": [{"type": "link", "attrs": {"href": part}}]})
        else:
            out.append({"type": "text", "text": part.replace("**", "")})
    return out


def adf(md: str) -> dict:
    """Minimal Markdown to Atlassian Document Format: headings, lists, code blocks, paragraphs."""
    content, lines, i = [], md.splitlines(), 0
    while i < len(lines):
        line = lines[i]
        if line.startswith("```"):
            body = []
            i += 1
            while i < len(lines) and not lines[i].startswith("```"):
                body.append(lines[i])
                i += 1
            block = {"type": "codeBlock"}
            if "\n".join(body):
                block["content"] = [{"type": "text", "text": "\n".join(body)}]
            content.append(block)
        elif re.match(r"^#{1,6} ", line):
            level = len(line) - len(line.lstrip("#"))
            text = _inline(line[level:].strip())
            if text:
                content.append({"type": "heading", "attrs": {"level": min(level + 1, 6)}, "content": text})
        elif re.match(r"^\s*([-*]|\d+\.) ", line):
            ordered = bool(re.match(r"^\s*\d", line))
            items = []
            while i < len(lines) and re.match(r"^\s*([-*]|\d+\.) ", lines[i]):
                text = _inline(re.sub(r"^\s*([-*]|\d+\.) (\[[ x]\] )?", "", lines[i]))
                items.append({"type": "listItem", "content": [{"type": "paragraph", "content": text}]})
                i += 1
            content.append({"type": "orderedList" if ordered else "bulletList", "content": items})
            continue
        elif line.strip():
            content.append({"type": "paragraph", "content": _inline(line.strip())})
        i += 1
    return {"type": "doc", "version": 1, "content": content or [{"type": "paragraph", "content": []}]}


def section(md: str, name: str) -> str:
    """The body under the first heading that starts with `name`, without the heading."""
    m = re.search(rf"^#{{1,6}}\s*{name}\b[^\n]*\n(.*?)(?=^#{{1,6}}\s|\Z)", md or "", re.M | re.S | re.I)
    return m.group(1).strip() if m else ""


# --------------------------------------------------------------------------- providers
class Jira:
    def __init__(self, cfg: dict):
        j = cfg["jira"]
        self.cfg = j
        self.base = (os.environ.get("JIRA_BASE_URL") or j["base_url"]).rstrip("/")
        self.version = str(j["api_version"])
        email, token, pat = (os.environ.get(j[k], "") for k in ("email_env", "token_env", "pat_env"))
        if email and token:
            self.auth = "Basic " + base64.b64encode(f"{email}:{token}".encode()).decode()
        elif pat:
            self.auth = f"Bearer {pat}"
        else:
            raise fl.FactoryError(f"Jira credentials are not set: export {j['email_env']} and {j['token_env']} "
                                  f"(Jira Cloud) or {j['pat_env']} (Data Center) before starting Claude Code")

    def call(self, method: str, path: str, body=None):
        req = urllib.request.Request(f"{self.base}/rest/api/{self.version}/{path}", method=method,
                                     data=json.dumps(body).encode() if body is not None else None,
                                     headers={"Authorization": self.auth, "Accept": "application/json",
                                              "Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                raw = r.read()
        except urllib.error.HTTPError as e:
            detail = e.read().decode("utf-8", "replace")[:400]
            hint = {401: " (check the credentials)", 403: " (the account lacks permission)",
                    404: " (check base_url and the project key)"}.get(e.code, "")
            raise fl.FactoryError(f"Jira {method} {path} failed with {e.code}{hint}: {detail}")
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            raise fl.FactoryError(f"Jira at {self.base} is unreachable: {getattr(e, 'reason', e)}")
        return json.loads(raw) if raw else {}

    def doc(self, md: str):
        return adf(md) if self.version == "3" else md

    def url(self, key: str) -> str:
        return f"{self.base}/browse/{key}"

    def create(self, summary: str, description: str, parent: str | None = None, epic=False) -> dict:
        fields = {"project": {"key": self.cfg["project"]}, "summary": summary[:250],
                  "issuetype": {"name": self.cfg["epic_issue_type" if epic else "issue_type"]},
                  "description": self.doc(description)}
        if self.cfg.get("labels"):
            fields["labels"] = list(self.cfg["labels"])
        if parent:
            fields["parent"] = {"key": parent}
        key = self.call("POST", "issue", {"fields": fields})["key"]
        return {"key": key, "url": self.url(key)}

    def comment(self, key: str, md: str):
        self.call("POST", f"issue/{key}/comment", {"body": self.doc(md)})

    def transition(self, key: str, event: str):
        want = (self.cfg.get("transitions") or {}).get(event)
        if not want:
            return None
        options = self.call("GET", f"issue/{key}/transitions").get("transitions", [])
        match = next((t for t in options if want.lower() in (t["name"].lower(), t.get("to", {}).get("name", "").lower())), None)
        if not match:
            names = ", ".join(t["name"] for t in options) or "none"
            raise fl.FactoryError(f"{key} has no transition to '{want}' from its current status (available: {names})")
        self.call("POST", f"issue/{key}/transitions", {"transition": {"id": match["id"]}})
        return want

    def ping(self) -> str:
        me = self.call("GET", "myself")
        return me.get("displayName") or me.get("name") or "ok"


class Command:
    """`create` prints `KEY URL` as its last line. `event` gets {key} {event} {url} {body_file}."""

    def __init__(self, cfg: dict, cwd):
        self.cfg, self.cwd = cfg["command"], cwd

    def _run(self, argv) -> str:
        try:
            p = subprocess.run(argv, cwd=self.cwd, capture_output=True, text=True, timeout=120)
        except (FileNotFoundError, subprocess.TimeoutExpired) as e:
            raise fl.FactoryError(f"tracker command {argv[0]} failed: {e}")
        if p.returncode != 0:
            raise fl.FactoryError(f"tracker command failed: {(p.stderr or p.stdout).strip()[:400]}")
        lines = p.stdout.strip().splitlines()
        return lines[-1] if lines else ""

    def create(self, summary, description, parent=None, epic=False, body_file=""):
        out = self._run([a.format(title=summary, body_file=body_file, parent=parent or "",
                                  kind="epic" if epic else "issue") for a in self.cfg["create"]]).split()
        if not out or not fl.TICKET_KEY.fullmatch(out[0]):
            raise fl.FactoryError(f"tracker create command must print 'KEY URL', got {' '.join(out)!r}")
        return {"key": out[0], "url": out[1] if len(out) > 1 else ""}

    def comment(self, key, md, body_file=""):
        self.event(key, "comment", "", body_file)

    def event(self, key, event, url="", body_file=""):
        if self.cfg.get("event"):
            self._run([a.format(key=key, event=event, url=url, body_file=body_file) for a in self.cfg["event"]])

    def transition(self, key, event):
        self.event(key, event)
        return event

    def ping(self):
        return "command provider"


def provider(store: fl.Store):
    cfg = store.config()["tracker"]
    if cfg["provider"] == "jira":
        return Jira(cfg)
    if cfg["provider"] == "command":
        return Command(cfg, store.main)
    return None


# --------------------------------------------------------------------------- run hooks
def description(run: fl.Run) -> str:
    request = (run.text("intake.md") or "").strip()[:1500]
    if run.follow_up:
        # The spec is the parent's: its Goal describes work already merged, not this request.
        goal = f"Follow-up to run `{run.follow_up}`.\n\n{request}"
    else:
        goal = section(run.text("spec.md") or "", "goals?") or request
    lines = [goal, "", "## Acceptance criteria", *[f"- {c}" for c in run.acceptance()], "",
             f"Delivered by software factory run `{run.id}` on branch `{run.meta['branch']}`.",
             "The approved spec and every review are attached to the pull request."]
    return "\n".join(lines)


def _epic_ticket(run: fl.Run, p) -> str | None:
    if not run.meta.get("epic"):
        return None
    epic = fl.Epic(run.store, run.meta["epic"])
    with run.store.lock(epic.id):
        epic.reload()
        if not epic.meta.get("ticket"):
            intake = (epic.dir / "intake.md").read_text(encoding="utf-8")
            body = "\n".join([intake.strip()[:3000], "", "## Items", *[
                f"- {i['title']}" for i in (epic.meta.get("plan") or {}).get("items", [])]])
            epic.meta["ticket"] = _create(p, run, epic.meta["title"], body, epic=True)
            epic.save()
        return epic.meta["ticket"]["key"]


def _create(p, run, summary, body, parent=None, epic=False) -> dict:
    if isinstance(p, Command):
        path = run.art / ("ticket-epic.md" if epic else "ticket-body.md")
        fl.write_text(path, body)
        return p.create(summary, body, parent, epic, body_file=str(path))
    return p.create(summary, body, parent, epic)


def ensure_ticket(run: fl.Run) -> dict:
    """Create or link the run's ticket. Raises when the tracker is required and unreachable."""
    existing = run.data("ticket.json")
    if existing is not None:
        return existing
    cfg = run.store.config()["tracker"]
    try:
        p = provider(run.store)
        if p is None:
            raise fl.FactoryError("tracker.provider is none")
        if run.meta.get("ticket"):
            key = run.meta["ticket"]
            rec = {"key": key, "url": p.url(key) if isinstance(p, Jira) else "", "linked": True}
            _comment(p, run, key, "\n".join([
                f"The software factory picked this up as run `{run.id}`. The plan is approved.", "",
                "## Acceptance criteria", *[f"- {c}" for c in run.acceptance()]]))
        else:
            parent = None
            try:
                parent = _epic_ticket(run, p)
            except fl.FactoryError as e:
                run.event("ticket_error", f"epic ticket: {e}")
            rec = {**_create(p, run, run.meta["title"], description(run), parent), "linked": False, "parent": parent}
        rec["ts"] = fl.now()
        _transition(p, run, rec["key"], "started")
    except fl.FactoryError as e:
        if cfg["required"]:
            run.event("ticket_error", str(e))
            raise
        rec = {"error": str(e), "ts": fl.now()}
    fl.write_json(run.art / "ticket.json", rec)
    run.event("ticket", rec.get("key") or f"skipped: {rec['error']}")
    return rec


def _comment(p, run, key, md):
    if isinstance(p, Command):
        path = run.art / "ticket-comment.md"
        fl.write_text(path, md)
        p.comment(key, md, body_file=str(path))
    else:
        p.comment(key, md)


def _transition(p, run, key, event):
    try:
        done = p.transition(key, event)
        if done:
            run.event("ticket_moved", f"{key} -> {done}")
    except fl.FactoryError as e:
        run.event("ticket_error", str(e))


def _best_effort(run: fl.Run, action):
    t = run.data("ticket.json") or {}
    if not t.get("key"):
        return
    try:
        p = provider(run.store)
        if p:
            action(p, t["key"])
    except fl.FactoryError as e:
        run.event("ticket_error", str(e))


def on_pr(run: fl.Run, pr: dict, updated=False):
    def act(p, key):
        if updated:
            _comment(p, run, key, f"Pull request updated to commit `{pr['sha'][:12]}`: {pr['url']}")
            return
        _comment(p, run, key, f"Pull request opened for review: {pr['url']}\n\n"
                              "Every factory gate passed on this commit. A person reviews and merges it.")
        _transition(p, run, key, "pr_open")
    _best_effort(run, act)


def on_merged(run: fl.Run):
    def act(p, key):
        _comment(p, run, key, "The pull request was merged.")
        _transition(p, run, key, "merged")
    _best_effort(run, act)
