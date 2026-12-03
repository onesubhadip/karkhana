"""Factory core: state store, gates and the deterministic "what happens next" logic.

The stage of a run is never stored. It is derived from recorded evidence (artifacts,
verdicts bound to a hash or commit, approvals), so a crashed or restarted session
resumes exactly where the evidence says it is, and no agent can talk its way past a gate.
"""
from __future__ import annotations

import contextlib
import fnmatch
import hashlib
import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

WORK_DIR = ".factory-work"          # per-worktree scratch space for agents
CONFIG_PATH = ".claude/factory.json"
SEVERITIES = ("blocker", "major", "minor", "nit")
REVIEWERS = ("code", "security", "jvm")
CRITERION_STATES = ("met", "unmet", "untested")
TICKET_KEY = re.compile(r"[A-Z][A-Z0-9_]+-\d+")
# Headings a spec must have. Cheap models skip sections; this is a floor, not a style guide.
SPEC_SECTIONS = {
    "Goal": r"^goals?\b", "Non-goals": r"non-?goals?|out of scope", "Design": r"design|approach",
    "Tasks": r"tasks|implementation steps", "Test plan": r"test(ing)? plan|tests",
}
LANES = ("full", "quick")
# Events that mean the run moved forward. Agent attempts are counted since the last one.
PROGRESS = {"created", "submitted", "plan_review", "review", "verify", "approved", "feedback",
            "pr", "ticket", "merged", "rerouted", "plan_required", "refreshed"}
DASHBOARD_PORT = 8787

DEFAULT_CONFIG = {
    "base_branch": "main",
    # Strings always run. {"cmd": ..., "paths": [globs]} runs only when the diff touches its paths;
    # {changed_files} and {changed_dirs} in a command become the diff's files and directories.
    "verify": [],
    "verify_timeout_seconds": 1800,
    "verify_concurrency": None,      # parallel verifies per repository; null: max(1, cpus // 4)
    "require_plan_approval": True,
    "max_plan_rounds": 3,
    "max_fix_rounds": 3,
    "max_agent_attempts": 3,
    "jvm_review": {
        "path_globs": [],
        "content_signals": [
            r"\bsynchronized\b", r"\bvolatile\b", r"\bAtomic\w+", r"\b\w*Lock\b",
            r"\bThread(Local)?\b", r"\bExecutor\w*", r"\bCompletableFuture\b",
            r"\.(parallel)?[sS]tream\(", r"\bByteBuffer\b", r"\bUnsafe\b", r"\bVarHandle\b",
            r"\bBigDecimal\b", r"\bConcurrent\w+", r"\bRingBuffer\b", r"-XX:",
        ],
        "always_files": ["*.vmoptions", "jvm.options", "*.jfc"],
    },
    "pr": {"provider": "github", "draft": True, "command": [], "status_command": []},
    "tracker": {
        "provider": "none",          # none | jira | command
        "required": True,            # false: a tracker outage never blocks a run
        "jira": {
            "base_url": "", "project": "", "issue_type": "Story", "epic_issue_type": "Epic",
            "labels": ["factory"], "api_version": "3",
            "transitions": {"started": "In Progress", "pr_open": "In Review", "merged": "Done"},
            "email_env": "JIRA_EMAIL", "token_env": "JIRA_API_TOKEN", "pat_env": "JIRA_PAT",
        },
        "command": {"create": [], "event": []},
    },
    # exclusive_paths: globs no two active items may both change (lockfiles, migrations, the version
    # file). hold_on_overlap: the old rule, holding items whose `touches` overlap at all.
    "epic": {"max_active": 3, "exclusive_paths": [], "hold_on_overlap": False},
    # A run whose branch conflicts with origin/<base>, or is more than max_behind_commits behind it
    # (null: never for that reason alone), merges the base in with `factory refresh` before its PR.
    "refresh": {"max_behind_commits": 50},
    "autopilot": {"interval_seconds": 60, "stale_seconds": 180, "agent_timeout_seconds": 1800},
    # Smart routing. Matching rules: risk_paths and path_globs use path_matches(); dependency_files
    # match a file's basename with fnmatch, or its full path with path_matches().
    "routing": {
        "quick_lane": {
            "max_changed_lines": 60,
            "risk_paths": [
                ".claude/factory.json", "lib/hooks.py", "hooks/",
                ".github/", ".gitlab-ci.yml", ".circleci/", ".buildkite/", "Jenkinsfile", "azure-pipelines.yml",
                "auth/", "*/auth/*", "*/auth*", "*/Auth*",
                "migrations/", "*/migrations/*", "*/migration/*", "db/migrate/", "*/db/migrate/*",
            ],
            "dependency_files": [
                "package.json", "package-lock.json", "npm-shrinkwrap.json", "yarn.lock", "pnpm-lock.yaml",
                "requirements*.txt", "Pipfile", "Pipfile.lock", "pyproject.toml", "poetry.lock", "uv.lock",
                "setup.py", "setup.cfg", "pom.xml", "build.gradle", "build.gradle.kts", "settings.gradle",
                "settings.gradle.kts", "gradle.lockfile", "libs.versions.toml", "go.mod", "go.sum",
                "Cargo.toml", "Cargo.lock", "Gemfile", "Gemfile.lock", "composer.json", "composer.lock",
                "*.csproj", "packages.lock.json",
            ],
        },
        # Triage uses these to decide the security reviewer: a changed path matching path_globs, or an
        # added line matching content_signals, calls for it.
        "security_review": {
            "path_globs": ["hooks/", "lib/hooks.py", ".claude/", ".github/", "auth/", "*/auth/*",
                           "*/security/*", "*/crypto/*"],
            "content_signals": [
                # subprocess and dynamic code loading
                r"\bsubprocess\b", r"\bos\.system\b", r"\bPopen\b", r"\bProcessBuilder\b",
                r"\bRuntime\.getRuntime\(\)\.exec\b", r"\bshell\s*=\s*True\b", r"\bexec(Sync|File)?\(",
                # ... Python (the compile pattern is the builtin only, not re.compile( or def compile()
                r"\bos\.(popen|exec|spawn)\w*\(", r"\bcreate_subprocess_(exec|shell)\b", r"\bpty\.spawn\(",
                r"\b__import__\(", r"\b(import_module|spec_from_file_location)\(", r"(?<![\w.])(?<!def )compile\(",
                # ... Kotlin and JVM
                r"\bClass\.forName\(", r"\b(ScriptEngine\w*|URLClassLoader)\b",
                # file I/O
                r"\bopen\(", r"\.(read|write)_(text|bytes)\(", r"\bFiles\.\w+\(", r"\bFile(Input|Output)Stream\b",
                r"\bfs\.\w+\(",
                # ... Python (archives cover Python and JVM)
                r"\bshutil\.\w+\(",
                r"\bos\.(remove|removedirs|rename|renames|replace|symlink|link|truncate|mkdir|makedirs)\(",
                r"\.(unlink|rmdir|chmod|chown|symlink_to|hardlink_to)\(",
                r"\b(tarfile|zipfile|ZipFile|ZipInputStream)\b", r"\bmk(s|d)?temp\(",
                # ... Kotlin and JVM
                r"\.(read|write|append)(Text|Bytes|Lines)\(",
                r"\.(bufferedReader|bufferedWriter|printWriter|inputStream|outputStream)\(",
                r"\.(forEachLine|useLines|deleteRecursively|copyRecursively|renameTo)\b",
                r"\b(File(Reader|Writer)|RandomAccessFile)\b", r"\.mkdirs\(", r"\bcreateTemp(File|Directory)\(",
                # network I/O
                r"\burllib\b", r"\brequests\.\w+\(", r"\bhttp\.client\b", r"\bsocket\b", r"\bfetch\(",
                r"\bHttpClient\b", r"\bURLConnection\b",
                # ... Python (grpc covers Python and Kotlin)
                r"\burlopen\(", r"\b(httpx|aiohttp|urllib3|pycurl)\b",
                r"\b(smtplib|ftplib|telnetlib|paramiko|xmlrpc)\b", r"\b(http\.server|socketserver|websockets?)\b",
                r"\basyncio\.(open_(unix_)?connection|start_(unix_)?server)\(", r"\bgrpc\b",
                r"\b(ssl\.\w+|wrap_socket)\(",
                # ... Python web handlers (Flask, FastAPI, Django)
                r"@\w+\.(route|api_route|get|post|put|patch|delete|websocket)\(",
                r"\brequest\.(args|form|files|json|get_json|values|data|GET|POST|body|query_params|cookies|headers)\b",
                r"\burlpatterns\b",
                # ... Kotlin and JVM
                r"\bHttps?URLConnection\b", r"\b\w*Socket\w*\b", r"\.open(Connection|Stream)\(",
                r"\b(OkHttpClient|Retrofit|RestTemplate|WebClient|RestClient)\b",
                # ... Kotlin and JVM web handlers (Spring, JAX-RS/Retrofit, Ktor)
                r"@(Get|Post|Put|Patch|Delete|Request)Mapping\b",
                r"@(RequestBody|RequestParam|RequestHeader|RequestPart|PathVariable|RestController|Controller)\b",
                r"@(GET|POST|PUT|PATCH|DELETE)\b", r"\bcall\.(receive\w*|parameters|request)\b", r"\bembeddedServer\(",
                r"\brouting\s*\{",
                # hooks
                r"\bhookSpecificOutput\b", r"\b(PreToolUse|PostToolUse|UserPromptSubmit)\b",
                # input parsing
                r"\bjson\.loads?\(", r"\bpickle\.loads?\(", r"\byaml\.(full_|unsafe_)?load(_all)?\(", r"\beval\(",
                r"\bJSON\.parse\(", r"\bObjectMapper\b", r"\b[Dd]eserializ\w*",
                # ... Python
                r"\b(marshal|dill|cloudpickle|joblib|torch)\.loads?\(", r"\b(Unpickler|read_pickle)\b",
                r"\ballow_pickle\s*=\s*True\b", r"\b(xml\.(etree|dom|sax)|lxml|xmltodict)\b",
                r"\b(etree|ElementTree|ET|minidom)\.(parse|fromstring|XML|iterparse|parseString)\(",
                # ... Kotlin and JVM (decodeFromString<T> has no "(" after the name)
                r"\bObjectInputStream\b", r"\breadObject\(", r"\bdecodeFrom\w+", r"\.fromJson\b", r"\.readValue\b",
                r"\bjacksonObjectMapper\b", r"\bYaml\(", r"\b(DocumentBuilder|SAXParser|XMLInput|Transformer)Factory\b",
            ],
        },
    },
}


class FactoryError(Exception):
    pass


# --------------------------------------------------------------------------- basics
TIME_FORMAT = "%Y-%m-%dT%H:%M:%SZ"


def now() -> str:
    return datetime.now(timezone.utc).strftime(TIME_FORMAT)


# ISO 8601 with a zone; fractional seconds of any length. Not fromisoformat: before Python 3.11
# it rejects "Z" and fractions that are not 3 or 6 digits, and gh prints both.
_ISO_TIME = re.compile(r"(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2}):(\d{2})(?:\.\d+)?"
                       r"(?:([Zz])|([+-])(\d{2}):?(\d{2}))")
_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)


def normalise_time(value) -> str | None:
    """A host's timestamp in now()'s format (UTC), or None when it gives no usable time.
    Zone-less values and anything before 1970 (gh's zero time is 0001-01-01) count as no time."""
    if not isinstance(value, str):
        return None
    m = _ISO_TIME.fullmatch(value.strip())
    if not m:
        return None
    y, mo, d, h, mi, s, z, sign, oh, om = m.groups()
    try:
        offset = timedelta(0) if z else (1 if sign == "+" else -1) * timedelta(hours=int(oh), minutes=int(om))
        t = datetime(int(y), int(mo), int(d), int(h), int(mi), int(s), tzinfo=timezone(offset))
        t = t.astimezone(timezone.utc)
    except (ValueError, OverflowError):
        return None
    return t.strftime(TIME_FORMAT) if t >= _EPOCH else None


def parse_merge_state(stdout: str) -> dict:
    """What a PR host says about a PR: gh's `--json state,mergedAt` object (whole output or its
    last line), or a last line `STATE [TIMESTAMP]`. Earlier lines (script logging) are ignored."""
    text = (stdout or "").strip()
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    obj = None
    for candidate in (text, lines[-1] if lines else ""):
        with contextlib.suppress(ValueError):
            parsed = json.loads(candidate)
            if isinstance(parsed, dict):
                obj = parsed
                break
    if obj is not None:
        state, merged_at = obj.get("state"), obj.get("mergedAt")
    else:
        words = lines[-1].split() if lines else []
        state = words[0] if words else None
        merged_at = words[1] if len(words) > 1 else None
    state = state.strip().upper() if isinstance(state, str) else ""
    return {"state": state or "UNKNOWN", "merged_at": normalise_time(merged_at)}


def sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def git(args, cwd=None, check=True, raw=False, ok_codes=(0,), returncode=False):
    """Stdout of git, stripped. With `raw` it is exactly what git wrote, decoded as UTF-8 but with
    no universal-newline translation (a lone CR stays a CR) and no strip. With `returncode`, the
    exit code instead (an exit outside `ok_codes` still raises when `check`)."""
    # Optional locks off: the dashboard polls `git status` while agents are committing.
    text = {} if raw else {"text": True, "encoding": "utf-8", "errors": "replace"}
    p = subprocess.run(["git", *args], cwd=cwd, capture_output=True, **text,
                       env={**os.environ, "GIT_OPTIONAL_LOCKS": "0"})
    out, err = p.stdout, p.stderr
    if raw:
        out, err = out.decode("utf-8", "replace"), err.decode("utf-8", "replace")
    if check and p.returncode not in ok_codes:
        raise FactoryError(f"git {' '.join(args)} failed: {err.strip()}")
    if returncode:
        return p.returncode
    return out if raw else out.strip()


def repo_paths(cwd=None):
    """Return (worktree_root, git_common_dir, main_checkout_root)."""
    cwd = str(cwd or os.getcwd())
    top = Path(git(["rev-parse", "--show-toplevel"], cwd)).resolve()
    common = Path(git(["rev-parse", "--git-common-dir"], cwd))
    if not common.is_absolute():
        common = Path(cwd) / common
    common = common.resolve()
    return top, common, common.parent


def read_json(path: Path, default=None):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return default


def write_text(path: Path, text: str):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def write_json(path: Path, data):
    write_text(path, json.dumps(data, indent=2))


def merge(base: dict, over: dict) -> dict:
    out = dict(base)
    for k, v in (over or {}).items():
        out[k] = merge(out[k], v) if isinstance(v, dict) and isinstance(out.get(k), dict) else v
    return out


def slug(text: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    return (s[:32].rstrip("-")) or "work"


def pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except (PermissionError, OSError):
        return True
    return True


def plain_base(base: str, remotes: list[str]) -> str:
    """The branch a base names: `origin/main` -> `main`; `feature/x` stays as it is.

    Factory fetches from and opens pull requests against origin only, so a base qualified
    by any other remote is refused instead of silently becoming origin's branch.
    """
    remote = max((r for r in remotes if r and base.startswith(r + "/")), key=len, default=None)
    if remote is None:
        return base
    rest = base[len(remote) + 1:]
    if not rest or rest == "HEAD":
        raise FactoryError(f"base {base!r} does not name a branch; use a branch name such as main")
    if remote != "origin":
        raise FactoryError(f"base {base!r} names remote {remote!r}, but factory fetches from and opens "
                           f"pull requests against origin; pass the branch name without the remote, "
                           f"e.g. {rest!r}")
    return rest


def check_config(cfg: dict) -> list[str]:
    """Problems with a merged configuration, worded for the person who has to fix them."""
    bad = []

    def want(cond, msg):
        if not cond:
            bad.append(msg)

    want(isinstance(cfg.get("base_branch"), str) and cfg["base_branch"], "base_branch must be a branch name")
    want(isinstance(cfg.get("verify"), list) and all(verify_entry_ok(c) for c in cfg["verify"]),
         'verify must be a list of shell commands, or {"cmd": "...", "paths": ["glob", ...]} objects')
    vc = cfg.get("verify_concurrency")
    want(vc is None or (isinstance(vc, int) and not isinstance(vc, bool) and vc > 0),
         "verify_concurrency must be a positive whole number, or null for one per 4 CPUs")
    for k in ("verify_timeout_seconds", "max_plan_rounds", "max_fix_rounds", "max_agent_attempts"):
        want(isinstance(cfg.get(k), int) and cfg[k] > 0, f"{k} must be a positive whole number")
    want(isinstance(cfg.get("require_plan_approval"), bool), "require_plan_approval must be true or false")
    pr = cfg.get("pr", {})
    want(pr.get("provider") in ("github", "command", "manual", "none"),
         "pr.provider must be github, command, manual or none")
    if pr.get("provider") == "command":
        want(bool(pr.get("command")), "pr.provider is command, so pr.command must be set")
    tr = cfg.get("tracker", {})
    want(tr.get("provider") in ("none", "jira", "command"), "tracker.provider must be none, jira or command")
    if tr.get("provider") == "jira":
        j = tr.get("jira", {})
        want(str(j.get("base_url") or os.environ.get("JIRA_BASE_URL", "")).startswith(("https://", "http://")),
             "tracker.jira.base_url must be your Jira URL, e.g. https://yourco.atlassian.net")
        want(bool(j.get("project")), "tracker.jira.project must be a Jira project key, e.g. PRICE")
        want(str(j.get("api_version")) in ("2", "3"), "tracker.jira.api_version must be 3 (Cloud) or 2 (Data Center)")
    if tr.get("provider") == "command":
        want(bool(tr.get("command", {}).get("create")), "tracker.provider is command, so tracker.command.create must be set")
    ep = cfg.get("epic", {})
    want(isinstance(ep.get("max_active"), int) and ep["max_active"] > 0,
         "epic.max_active must be a positive whole number")
    ex = ep.get("exclusive_paths")
    want(isinstance(ex, list) and all(isinstance(g, str) and g.strip("/") for g in ex),
         "epic.exclusive_paths must be a list of path globs")
    want(isinstance(ep.get("hold_on_overlap"), bool), "epic.hold_on_overlap must be true or false")
    behind = (cfg.get("refresh") or {}).get("max_behind_commits")
    want(behind is None or (isinstance(behind, int) and not isinstance(behind, bool) and behind >= 0),
         "refresh.max_behind_commits must be a whole number, or null to refresh only on conflicts")
    ap = cfg.get("autopilot") or {}
    for k in ("interval_seconds", "stale_seconds", "agent_timeout_seconds"):
        want(isinstance(ap.get(k), int) and not isinstance(ap.get(k), bool) and ap[k] > 0,
             f"autopilot.{k} must be a positive whole number")
    check_routing(cfg.get("routing"), want)
    return bad


def verify_entry_ok(entry) -> bool:
    if isinstance(entry, str):
        return bool(entry.strip())
    if not isinstance(entry, dict) or set(entry) - {"cmd", "paths"}:
        return False
    paths = entry.get("paths", [])
    return (isinstance(entry.get("cmd"), str) and bool(entry["cmd"].strip()) and isinstance(paths, list)
            and all(isinstance(g, str) and g for g in paths))


def verify_entries(cfg: dict) -> list[dict]:
    """The verify commands as {"cmd", "paths"}; a plain string has no paths and always runs."""
    return [{"cmd": e, "paths": []} if isinstance(e, str) else {"cmd": e["cmd"], "paths": list(e.get("paths") or [])}
            for e in cfg["verify"]]


def check_routing(routing, want):
    """The routing section's problems, reported through check_config()'s want()."""
    if not isinstance(routing, dict):
        want(False, "routing must be an object with quick_lane and security_review")
        return

    def globs(section, key):
        v = section.get(key)
        return isinstance(v, list) and all(isinstance(g, str) and g for g in v)

    quick = routing.get("quick_lane")
    if isinstance(quick, dict):
        n = quick.get("max_changed_lines")
        want(isinstance(n, int) and not isinstance(n, bool) and n > 0,
             "routing.quick_lane.max_changed_lines must be a positive whole number")
        for key in ("risk_paths", "dependency_files"):
            want(globs(quick, key), f"routing.quick_lane.{key} must be a list of path globs")
    else:
        want(False, "routing.quick_lane must be an object")
    sec = routing.get("security_review")
    if isinstance(sec, dict):
        want(globs(sec, "path_globs"), "routing.security_review.path_globs must be a list of path globs")
        signals = sec.get("content_signals")
        if globs(sec, "content_signals"):
            for p in signals:
                try:
                    re.compile(p)
                except re.error as e:
                    want(False, f"routing.security_review.content_signals has an invalid regular expression {p!r}: {e}")
        else:
            want(False, "routing.security_review.content_signals must be a list of regular expressions")
    else:
        want(False, "routing.security_review must be an object")


# --------------------------------------------------------------------------- store
_held = threading.local()


class Store:
    """Shared by every worktree of one repository: <git-common-dir>/factory."""

    def __init__(self, cwd=None):
        self.worktree, self.common, self.main = repo_paths(cwd)
        self.root = self.common / "factory"

    def raw_config(self) -> dict:
        # The main checkout's copy wins, so a build agent cannot relax its own gates
        # by editing the config inside its worktree.
        raw = read_json(self.main / CONFIG_PATH)
        if raw is None:
            raw = read_json(self.worktree / CONFIG_PATH, {})
        return raw

    def config(self) -> dict:
        try:
            cfg = merge(DEFAULT_CONFIG, self.raw_config())
        except json.JSONDecodeError as e:
            raise FactoryError(f"{CONFIG_PATH} is not valid JSON: {e}")
        problems = check_config(cfg)
        if problems:
            raise FactoryError(f"{CONFIG_PATH}: " + "; ".join(problems))
        return cfg

    @contextlib.contextmanager
    def lock(self, name: str, timeout=30.0, stale=900.0):
        """Cross-process lock. Re-entrant in one thread; a dead holder's lock is broken."""
        held = getattr(_held, "names", None)
        if held is None:
            held = _held.names = {}
        if held.get(name):
            held[name] += 1
            try:
                yield
            finally:
                held[name] -= 1
            return
        path = self.root / "locks" / f"{name}.lock"
        path.parent.mkdir(parents=True, exist_ok=True)
        deadline = time.time() + timeout
        while True:
            try:
                fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                os.write(fd, f"{os.getpid()} {time.time():.0f}".encode())
                break
            except FileExistsError:
                if self._stale(path, stale):
                    with contextlib.suppress(FileNotFoundError):
                        os.unlink(path)
                    continue
                if time.time() > deadline:
                    raise FactoryError(f"lock {path} is held by a running factory process")
                time.sleep(0.05)
        held[name] = 1
        try:
            yield
        finally:
            held.pop(name, None)
            os.close(fd)
            with contextlib.suppress(FileNotFoundError):
                os.unlink(path)

    @staticmethod
    def _stale(path: Path, stale: float) -> bool:
        try:
            pid, _, _ = path.read_text().partition(" ")
            age = time.time() - path.stat().st_mtime
        except (FileNotFoundError, ValueError):
            return False
        if pid.isdigit() and not pid_alive(int(pid)):
            return True
        return age > stale or (not pid and age > 5)

    def stale_locks(self) -> list[Path]:
        base = self.root / "locks"
        return [p for p in base.glob("*.lock") if self._stale(p, 900.0)] if base.exists() else []

    # runs ------------------------------------------------------------------
    def run_dir(self, run_id: str) -> Path:
        if not re.fullmatch(r"[a-z0-9][a-z0-9-]*", run_id or ""):
            raise FactoryError(f"invalid run id: {run_id!r}")
        return self.root / "runs" / run_id

    def run(self, run_id: str) -> "Run":
        d = self.run_dir(run_id)
        if not (d / "run.json").exists():
            raise FactoryError(f"unknown run: {run_id}")
        return Run(self, run_id)

    def runs(self):
        base = self.root / "runs"
        if not base.exists():
            return []
        return [Run(self, p.name) for p in sorted(base.iterdir()) if (p / "run.json").exists()]

    def run_for_worktree(self, path=None):
        target = Path(path or self.worktree).resolve()
        for r in self.runs():
            if Path(r.meta["worktree"]).resolve() == target:
                return r
        return None

    def new_id(self, kind: str, title: str) -> str:
        base = slug(title)
        n = 1
        while True:
            cand = base if n == 1 else f"{base}-{n}"
            if kind == "epic":
                cand = f"epic-{cand}"
            if not (self.root / "runs" / cand).exists() and not (self.root / "epics" / cand).exists():
                return cand
            n += 1

    def create_run(self, title: str, intake: str, base: str | None = None, epic=None, item=None,
                   fetch=True, ticket: str | None = None, lane: str = "full",
                   follow_up: str | None = None) -> "Run":
        cfg = self.config()
        base = base or cfg["base_branch"]
        # Before anything is fetched or created, so a refused base leaves nothing behind.
        remotes = git(["remote"], self.main, check=False).split()
        base = plain_base(base, remotes)
        if ticket and not TICKET_KEY.fullmatch(ticket):
            raise FactoryError(f"{ticket!r} does not look like a ticket key such as PRICE-123")
        if not intake.strip():
            raise FactoryError("the request is empty; describe what should be built")
        if lane not in LANES:
            raise FactoryError("lane must be full or quick")
        if follow_up is not None and lane == "quick":
            raise FactoryError("a follow-up run inherits its parent's spec and cannot use the quick lane")
        if lane == "quick":
            check_quick_intake(intake)
        parent = inherited = None
        if follow_up is not None:
            parent = self.run(follow_up)     # raises "unknown run: ..."
            inherited = self._inheritable_spec(parent)
        start = base
        # Network outside the lock, so a slow fetch never blocks other factories starting.
        if fetch and remotes:
            git(["fetch", "--quiet", "origin", base], self.main, check=False)
            if git(["rev-parse", "--verify", "--quiet", f"origin/{base}"], self.main, check=False):
                start = f"origin/{base}"
        base_sha = git(["rev-parse", "--verify", f"{start}^{{commit}}"], self.main)
        with self.lock("create"):
            run_id = self.new_id("run", title)
            branch = f"factory/{run_id}"
            wt = self.main / ".claude" / "worktrees" / f"factory-{run_id}"
            self._exclude()
            wt.parent.mkdir(parents=True, exist_ok=True)
            git(["worktree", "add", "-q", "-b", branch, str(wt), base_sha], self.main)
            (wt / WORK_DIR).mkdir(exist_ok=True)
            d = self.run_dir(run_id)
            meta = {
                "id": run_id, "title": title, "branch": branch, "base": base, "base_sha": base_sha,
                "worktree": str(wt), "epic": epic, "item": item, "created": now(), "ticket": ticket,
                "lane": lane, "follow_up": follow_up,
            }
            if parent is not None:
                meta["inherited_spec"] = inherited
            write_json(d / "run.json", meta)
            write_text(d / "artifacts" / "intake.md", intake.strip() + "\n")
            if parent is not None:
                # Byte for byte, so the new run's spec_hash() equals inherited_spec.
                for name in ("spec.md", "plan.json", "discovery.md", "questions.json", "answers.md"):
                    if (parent.art / name).exists():
                        shutil.copyfile(parent.art / name, d / "artifacts" / name)
        r = Run(self, run_id)
        r.event("created", f"branch {branch} from {base}@{base_sha[:8]}" + (f", ticket {ticket}" if ticket else "")
                + (f", follow-up of {follow_up}" if follow_up else ""))
        return r

    @staticmethod
    def _inheritable_spec(parent: "Run") -> str:
        """The spec hash a follow-up of `parent` inherits. Refuses a parent that is not merged, has
        no spec, or whose current spec was never approved or never built, because a follow-up skips
        the plan gates on the strength of the parent's."""
        stage = parent.next()["stage"]
        if stage != "done":
            raise FactoryError(f"run {parent.id} is at stage {stage}, not done; only a merged run can be followed up")
        if parent.text("spec.md") is None or parent.data("plan.json") is None:
            raise FactoryError(f"run {parent.id} has no spec to inherit; start a new run instead")
        h = parent.spec_hash()
        reviewed = any(v.get("spec_hash") == h and v.get("verdict") == "approve"
                       for v in parent.data("plan-reviews.json", []))
        if not (reviewed or parent.approvals(("awaiting_plan_approval", "plan_stuck"), h) or parent.inherits_spec(h)):
            raise FactoryError(f"run {parent.id}'s current spec was never approved; start a new run instead")
        build = parent.data("build.json") or {}
        if build.get("key", build.get("spec_hash")) != h:
            raise FactoryError(f"run {parent.id}'s current spec was never built; start a new run instead")
        return h

    def _exclude(self):
        path = self.common / "info" / "exclude"
        path.parent.mkdir(parents=True, exist_ok=True)
        have = path.read_text(encoding="utf-8") if path.exists() else ""
        missing = [p for p in (f"{WORK_DIR}/", ".claude/worktrees/") if p not in have.split()]
        if missing:
            with path.open("a", encoding="utf-8") as f:
                f.write(("" if have.endswith("\n") or not have else "\n") + "\n".join(missing) + "\n")


# --------------------------------------------------------------------------- run
def normalise_questions(raw) -> list[dict]:
    """Discovery questions: plain strings (old runs) or {question, why, options, recommended}."""
    if not isinstance(raw, list):
        raise FactoryError("discovery --meta must be a JSON list of questions")
    out = []
    for q in raw:
        if isinstance(q, str) and q.strip():
            out.append({"question": q.strip(), "why": "", "options": [], "recommended": ""})
        elif isinstance(q, dict) and isinstance(q.get("question"), str) and q["question"].strip():
            opts = q.get("options") or []
            if not isinstance(opts, list) or not all(isinstance(o, str) for o in opts):
                raise FactoryError("question options must be a list of strings")
            out.append({"question": q["question"].strip(), "why": str(q.get("why") or ""),
                        "options": opts[:4], "recommended": str(q.get("recommended") or "")})
        else:
            raise FactoryError("each question needs a non-empty 'question' text")
    if len(out) > 5:
        raise FactoryError("ask at most 5 questions; keep only those whose answer changes the design")
    return out


def headings(markdown: str) -> set[str]:
    return {re.sub(r"[^a-z -]", "", m.group(1).lower()).strip()
            for m in re.finditer(r"^#{1,6}\s+(.+?)\s*$", markdown, re.M)}


_HEADING = re.compile(r"^#{1,6}\s+(.+?)\s*$")
_BULLET = re.compile(r"^\s*(?:[-*+]|\d+[.)])(?:\s+(.*))?$")


def _acceptance_section(text: str) -> tuple[int, int] | None:
    """Line range (start, end) of the body under the first `Acceptance criteria` heading, or None."""
    lines = text.splitlines()
    for i, line in enumerate(lines):
        m = _HEADING.match(line)
        if m and m.group(1).rstrip(":").strip().lower() == "acceptance criteria":
            end = next((j for j in range(i + 1, len(lines)) if _HEADING.match(lines[j])), len(lines))
            return i + 1, end
    return None


def intake_criteria(text: str) -> list[str]:
    """The bullets under the intake's first `Acceptance criteria` heading (any level, any case,
    optional trailing colon), up to the next heading. An indented non-bullet line continues the
    bullet before it. The quick lane uses these as its acceptance criteria."""
    span = _acceptance_section(text)
    if span is None:
        return []
    items, current = [], None
    for line in text.splitlines()[span[0]:span[1]]:
        m = _BULLET.match(line)
        if m:
            current = [(m.group(1) or "").strip()]
            items.append(current)
        elif line.strip() and line[:1].isspace() and current is not None:
            current.append(line.strip())
        elif line.strip():
            current = None
    return [s for s in (" ".join(p for p in item if p).strip() for item in items) if s]


def check_quick_intake(text: str) -> list[str]:
    """The concreteness floor of the quick lane: a description, and 1 to 15 acceptance bullets.
    Returns the criteria, or raises naming everything that is missing."""
    span = _acceptance_section(text) or (0, 0)
    lines = text.splitlines()
    described = any(line.strip() and not _HEADING.match(line)
                    for i, line in enumerate(lines) if not span[0] <= i < span[1])
    criteria = intake_criteria(text)
    missing = []
    if not described:
        missing.append("a description of the change (text outside the headings and the acceptance criteria)")
    if not criteria:
        missing.append("an '## Acceptance criteria' heading with at least one bullet")
    if len(criteria) > 15:
        missing.append(f"at most 15 acceptance criteria, not {len(criteria)}: split the work with /factory:epic")
    if missing:
        raise FactoryError("the quick lane needs a concrete request; it is missing " + "; ".join(missing))
    return criteria


class Run:
    def __init__(self, store: Store, run_id: str):
        self.store, self.id = store, run_id
        self.dir = store.run_dir(run_id)
        self.meta = read_json(self.dir / "run.json")
        self.art = self.dir / "artifacts"

    @property
    def wt(self) -> Path:
        return Path(self.meta["worktree"])

    @property
    def lane(self) -> str:
        """The run's lane; runs from before lanes existed, and unknown values, are full."""
        lane = self.meta.get("lane")
        return lane if lane in LANES else "full"

    @property
    def follow_up(self) -> str | None:
        return self.meta.get("follow_up")

    def inherits_spec(self, spec_hash=None) -> bool:
        """True while this follow-up run's spec is still the one it inherited from its parent.
        `spec_hash` saves reading the files again when the caller already has the current hash."""
        inherited = self.meta.get("inherited_spec")
        if not (self.follow_up and inherited):
            return False
        return (spec_hash if spec_hash is not None else self.spec_hash()) == inherited

    def plan_inherited(self, spec_hash=None) -> bool:
        """True while this follow-up skips the plan gates on the strength of its parent's: its spec is
        still the inherited one, the human has not sent it back, and its diff never broke a limit.
        next() and the board both decide with this, so they cannot drift."""
        if spec_hash is None:
            spec_hash = self.spec_hash()
        return (self.inherits_spec(spec_hash) and not self.open_feedback("plan", spec_hash)
                and not self.meta.get("plan_required"))

    def set_lane(self, lane: str, reasons: list[str]) -> bool:
        """Move the run to another lane, recorded as a `rerouted` event. False when it is already there."""
        if lane not in LANES:
            raise FactoryError("lane must be full or quick")
        if not isinstance(reasons, list) or not reasons or not all(isinstance(r, str) for r in reasons):
            raise FactoryError("a lane change needs a non-empty list of reasons")
        with self.locked():
            self.meta = read_json(self.dir / "run.json")
            old = self.lane
            if lane == old:
                return False
            self.update(lane=lane)
            self.event("rerouted", f"{old} -> {lane}: " + "; ".join(reasons))
        return True

    def require_plan(self, reasons: list[str]) -> bool:
        """Send a follow-up through the plan gates, recorded as `plan_required` in run.json and one
        `plan_required` event. Never cleared. False when the run is already marked."""
        if not isinstance(reasons, list) or not reasons or not all(isinstance(r, str) for r in reasons):
            raise FactoryError("sending a follow-up through the plan gates needs a non-empty list of reasons")
        with self.locked():
            self.meta = read_json(self.dir / "run.json")
            if self.meta.get("plan_required"):
                return False
            self.update(plan_required=reasons)
            self.event("plan_required", "; ".join(reasons))
        return True

    def reroute(self) -> list[str]:
        """Move a quick run whose current diff breaks a quick-lane limit, or needs a reviewer other
        than code, to the full lane; or send a follow-up whose diff breaks a quick-lane limit through
        the plan gates. Returns the reasons, or [] when nothing changed. Decided from git and config
        alone, on the current head, so it runs again on every new commit."""
        pr = self.data("pr.json") or {}
        if self.meta.get("cancelled") or pr.get("merged"):
            return []
        quick = self.lane == "quick"
        # A follow-up is checked until it is marked, and only while it still skips the plan gates on
        # its parent's spec. Cheap checks first, so a plain full run never runs git here.
        follow_up = (not quick and bool(self.follow_up) and not self.meta.get("plan_required")
                     and self.inherits_spec())
        if not (quick or follow_up) or not self.wt.exists() or self.merging() or self.head() == self.diff_base():
            return []
        if follow_up:
            # The quick lane's size limits only: security and jvm reviews come from ordinary triage.
            reasons = self.quick_lane()["reasons"]
            if reasons:
                self.require_plan(reasons)
            return reasons
        triage = self.triage()
        reasons = self.quick_lane()["reasons"] + triage["security_reasons"] + triage["jvm_reasons"]
        if reasons:
            self.set_lane("full", reasons)
        return reasons

    def _refuse_if_rerouted(self):
        reasons = self.reroute()
        if reasons and not self.follow_up:
            raise FactoryError(f"run moved to the full lane: {'; '.join(reasons)}; run `factory next {self.id}`")
        marked = self.meta.get("plan_required")
        if self.follow_up and marked and self.inherits_spec():
            raise FactoryError(f"this follow-up is over the quick-lane limits, so it goes through the plan gates "
                               f"first: {'; '.join(marked)}; run `factory next {self.id}`")

    def locked(self):
        return self.store.lock(f"run-{self.id}")

    def update(self, **kw):
        with self.locked():
            self.meta = read_json(self.dir / "run.json")
            self.meta.update(kw)
            write_json(self.dir / "run.json", self.meta)

    def event(self, kind: str, detail: str = ""):
        # One short line per write with O_APPEND: atomic on local file systems.
        with (self.dir / "events.jsonl").open("a", encoding="utf-8") as f:
            f.write(json.dumps({"ts": now(), "kind": kind, "detail": detail[:500]}) + "\n")

    def events(self, limit=None):
        try:
            lines = (self.dir / "events.jsonl").read_text(encoding="utf-8").splitlines()
        except FileNotFoundError:
            return []
        out = []
        for line in lines[-limit:] if limit else lines:
            with contextlib.suppress(json.JSONDecodeError):
                out.append(json.loads(line))
        return out

    def text(self, name: str):
        p = self.art / name
        return p.read_text(encoding="utf-8") if p.exists() else None

    def data(self, name: str, default=None):
        return read_json(self.art / name, default)

    # git facts -------------------------------------------------------------
    def head(self) -> str:
        return git(["rev-parse", "HEAD"], self.wt)

    def dirty(self) -> list[str]:
        out = git(["status", "--porcelain", "--untracked-files=all"], self.wt)
        return [l for l in out.splitlines() if l and f"{WORK_DIR}/" not in l]

    def merging(self) -> bool:
        """True while a merge started by `factory refresh` waits for its conflicts to be resolved."""
        if (self.data("refresh.json") or {}).get("state") != "conflict":
            return False                  # cheap: only a conflicted refresh leaves a merge open
        return bool(git(["rev-parse", "-q", "--verify", "MERGE_HEAD"], self.wt, check=False))

    def upstream(self) -> str | None:
        """origin/<base> as last fetched, or None without a remote-tracking branch. Never fetches."""
        return git(["rev-parse", "-q", "--verify", f"refs/remotes/origin/{self.meta['base']}^{{commit}}"],
                   self.store.main, check=False) or None

    def refresh_needed(self, cfg: dict, conflicts_only=False) -> dict | None:
        """Why the branch must merge origin/<base> before it goes on, or None. Decided from local refs:
        `factory sync`, the autopilot and `factory refresh` fetch."""
        upstream = self.upstream()
        if not upstream or upstream == self.meta["base_sha"]:
            return None
        head = self.head()
        if git(["merge-base", "--is-ancestor", upstream, head], self.wt, check=False, ok_codes=(0, 1),
               returncode=True) == 0:
            return None
        files = merge_tree(head, upstream, self.wt) or []
        behind = int(git(["rev-list", "--count", f"{head}..{upstream}"], self.wt, check=False) or 0)
        limit = cfg["refresh"]["max_behind_commits"]
        base = f"origin/{self.meta['base']}"
        if files:
            return {"reason": f"conflicts with {base} in: " + ", ".join(files[:8]), "conflicts": files,
                    "behind": behind, "upstream": upstream}
        if not conflicts_only and limit is not None and behind > limit:
            return {"reason": f"{behind} commits behind {base}, over the limit of {limit}", "conflicts": [],
                    "behind": behind, "upstream": upstream}
        return None

    def patch_id(self, base: str, head: str) -> str:
        """`git patch-id --stable` of the change base..head: equal ids mean the same change, whatever
        line numbers it landed on. Empty for an empty change."""
        diff = git(["diff", "--no-color", "--no-ext-diff", "--no-textconv", "--full-index", base, head],
                   self.wt, raw=True)
        if not diff.strip():
            return ""
        p = subprocess.run(["git", "patch-id", "--stable"], cwd=self.wt, input=diff.encode("utf-8"),
                           capture_output=True)
        return (p.stdout.decode("utf-8", "replace").split() or [""])[0]

    def refresh(self) -> dict:
        """Merge origin/<base> into the branch: a merge commit, never a rebase, so reviews of the old
        commits stay true and an open PR takes it without a force push. Decided by the CLI alone:
        - clean merge, own change unchanged (same patch id): review verdicts carry over to the new
          head and only verify runs again;
        - clean merge, own change different: verify and the reviews run on the new head;
        - conflicts: the merge is left open for the builder, and the reviews run again after it."""
        cfg = self.store.config()
        n = self.next()
        if n["stage"] != "refresh":
            raise FactoryError(f"run {self.id} does not need a refresh (stage: {n['stage']})")
        if self.dirty():
            raise FactoryError("commit or discard changes before refreshing")
        base = self.meta["base"]
        if git(["remote"], self.store.main, check=False):
            git(["fetch", "--quiet", "origin", base], self.store.main, check=False)
        upstream = self.upstream()
        if not upstream:
            raise FactoryError(f"origin/{base} is not known; run `git fetch origin {base}`")
        old_head, old_base = self.head(), self.diff_base()
        before = self.patch_id(old_base, old_head)
        p = subprocess.run(["git", "merge", "--no-ff", "--no-edit", "-m",
                            f"Merge origin/{base} into {self.meta['branch']} (factory refresh)", upstream],
                           cwd=self.wt, capture_output=True, text=True, encoding="utf-8", errors="replace",
                           env={**os.environ, "GIT_MERGE_AUTOEDIT": "no"})
        rec = {"upstream": upstream, "old_head": old_head, "old_base": old_base, "ts": now(), "at": time.time()}
        if p.returncode != 0:
            files = [f for f in git(["diff", "--name-only", "--diff-filter=U"], self.wt, check=False).splitlines() if f]
            if not files:
                git(["merge", "--abort"], self.wt, check=False)
                raise FactoryError(f"git merge failed: {(p.stderr or p.stdout).strip()[:500]}")
            rec.update(state="conflict", files=files)
        else:
            head = self.head()
            after = self.patch_id(upstream, head)
            rec.update(head=head, files=[], state="carried" if before and before == after else "clean")
        with self.locked():
            self.meta = read_json(self.dir / "run.json")
            history = self.meta.get("refreshes", [])
            history.append({k: rec[k] for k in ("upstream", "old_base", "state", "ts")})
            self.meta.update(base_sha=upstream, refreshes=history[-20:])
            write_json(self.dir / "run.json", self.meta)
            write_json(self.art / "refresh.json", rec)
            if rec["state"] == "carried":
                self._carry_reviews(old_head, rec["head"])
        detail = {"conflict": f"conflicts in {len(rec['files'])} file(s): " + ", ".join(rec["files"][:6]),
                  "carried": "clean, own change unchanged: reviews carried over, verify runs again",
                  "clean": "clean, own change differs: verify and reviews run again"}[rec["state"]]
        self.event("refreshed", f"merged origin/{base}@{upstream[:8]}; {detail}")
        return rec

    def _carry_reviews(self, old: str, new: str):
        """Copy the verdicts of `old` to `new` (the same change, merged onto a newer base), and any
        human override of a dispute with them. Caller holds the run lock."""
        for r, v in self.reviews_at(old).items():
            write_json(self.art / "reviews" / f"{new[:12]}-{r}.json", {**v, "sha": new, "carried_from": old})
        approvals = self.data("approvals.json", [])
        carried = [{**a, "key": new, "carried_from": old} for a in approvals
                   if a["stage"] == "disputed" and a["key"] == old]
        if carried:
            write_json(self.art / "approvals.json", approvals + carried)

    def diff_base(self) -> str:
        """The commit this run's own change is measured from: base_sha, which `factory refresh` moves
        to the base it merged in. The merge base with HEAD, so a refresh whose merge is still in
        conflict (or was aborted) measures from the old base rather than showing the base's changes."""
        base = self.meta["base_sha"]
        head = self.head()
        cached = getattr(self, "_diff_base", None)
        if cached and cached[0] == (head, base):
            return cached[1]
        found = git(["merge-base", head, base], self.wt, check=False) or base
        self._diff_base = ((head, base), found)
        return found

    def span(self) -> str:
        return f"{self.diff_base()}..HEAD"

    def changed_files(self) -> list[str]:
        out = git(["diff", "--name-only", self.span()], self.wt)
        return [l for l in out.splitlines() if l]

    def diffstat(self) -> dict:
        span = self.span()
        out = git(["diff", "--shortstat", span], self.wt, check=False)
        num = lambda word: int((re.search(rf"(\d+) {word}", out) or [0, 0])[1])
        return {"files": num("file"), "added": num("insertion"), "removed": num("deletion"),
                "commits": int(git(["rev-list", "--count", "--no-merges", span], self.wt, check=False) or 0)}

    # spec ------------------------------------------------------------------
    def spec_hash(self):
        spec = self.text("spec.md")
        if spec is None:
            return None
        return sha(spec + "\0" + json.dumps(self.data("plan.json", {}), sort_keys=True))

    def acceptance(self) -> list[str]:
        if self.lane == "quick":
            return intake_criteria(self.text("intake.md") or "")
        criteria = list(self.data("plan.json", {}).get("acceptance_criteria", []))
        if self.inherits_spec():
            # The parent's criteria still hold, and the follow-up request adds its own. After a
            # spec revision only the new plan counts: the planner folds the request into it.
            criteria += [c for c in dict.fromkeys(intake_criteria(self.text("intake.md") or ""))
                         if c not in criteria]
        return criteria

    def build_key(self):
        """What a build report is bound to: the spec hash, or in the quick lane the intake (written
        once by create_run). The prefix keeps an intake key from ever equalling a spec hash."""
        if self.lane == "quick":
            return "intake-" + sha(self.text("intake.md") or "")
        return self.spec_hash()

    def questions(self) -> list[dict]:
        return normalise_questions(self.data("questions.json", []))

    def submit(self, kind: str, body: str, meta: str | None = None):
        if not body.strip():
            raise FactoryError(f"{kind} is empty")
        with self.locked():
            self._submit(kind, body, meta)
        self.event("submitted", kind)

    def _submit(self, kind, body, meta):
        if kind == "discovery":
            questions = normalise_questions(json.loads(meta) if meta else [])
            write_text(self.art / "discovery.md", body)
            write_json(self.art / "questions.json", questions)
        elif kind == "answers":
            if self.text("discovery.md") is None:
                raise FactoryError("no discovery yet")
            write_text(self.art / "answers.md", body)
        elif kind == "spec":
            if meta is None:
                raise FactoryError("spec needs --meta plan.json")
            plan = json.loads(meta)
            if not isinstance(plan, dict):
                raise FactoryError("plan.json must be a JSON object")
            paths = plan.get("touched_paths")
            if not isinstance(paths, list) or not paths or not all(isinstance(p, str) and p for p in paths):
                raise FactoryError("plan.json needs a non-empty touched_paths list of paths")
            crit = plan.get("acceptance_criteria")
            if not isinstance(crit, list) or not crit or not all(isinstance(c, str) and c.strip() for c in crit):
                raise FactoryError("plan.json needs a non-empty acceptance_criteria list of strings")
            if len(crit) > 15:
                raise FactoryError("more than 15 acceptance criteria: split the work with /factory:epic")
            if "needs_jvm_review" in plan and not isinstance(plan["needs_jvm_review"], bool):
                raise FactoryError("needs_jvm_review must be true or false")
            have = headings(body)
            missing = [name for name, pat in SPEC_SECTIONS.items() if not any(re.search(pat, h) for h in have)]
            if missing:
                raise FactoryError("spec.md is missing these sections (as headings): " + ", ".join(missing))
            meta_now = read_json(self.dir / "run.json")
            # The same formula as spec_hash(): a marked follow-up must fold its request into the spec.
            if (meta_now.get("plan_required")
                    and sha(body + "\0" + json.dumps(plan, sort_keys=True)) == meta_now.get("inherited_spec")):
                raise FactoryError("fold the follow-up request into the spec: this is the parent's spec unchanged")
            rev = len(list(self.art.glob("spec.v*.md"))) + 1
            write_text(self.art / "spec.md", body)
            write_text(self.art / f"spec.v{rev}.md", body)
            write_json(self.art / "plan.json", plan)
        elif kind == "build-report":
            if self.dirty():
                raise FactoryError("commit your work before submitting the build report")
            if self.merging():
                raise FactoryError("finish the merge first: resolve the conflicts, `git add` them and commit")
            if self.head() == self.diff_base():
                raise FactoryError("there are no commits on this run yet")
            if not any(re.search(r"^tests?\b|testing|verification", h) for h in headings(body)):
                raise FactoryError("the build report needs a '## Tests run' section listing what you ran")
            write_text(self.art / "build-report.md", body)
            write_json(self.art / "build.json", {"spec_hash": self.spec_hash(), "key": self.build_key(),
                                                 "sha": self.head(), "ts": now(), "at": time.time()})
        elif kind == "pr-summary":
            write_text(self.art / "pr-summary.md", body)
        else:
            raise FactoryError(f"unknown artifact kind: {kind}")

    # verdicts --------------------------------------------------------------
    @staticmethod
    def parse_verdict(raw: str, criteria: list[str] | None = None) -> dict:
        try:
            v = json.loads(raw)
        except json.JSONDecodeError as e:
            raise FactoryError(f"verdict is not valid JSON: {e}")
        if not isinstance(v, dict) or v.get("verdict") not in ("approve", "changes_requested"):
            raise FactoryError('verdict must be "approve" or "changes_requested"')
        findings = v.setdefault("findings", [])
        if not isinstance(findings, list):
            raise FactoryError("findings must be a list")
        for f in findings:
            if not isinstance(f, dict) or f.get("severity") not in SEVERITIES or not f.get("title"):
                raise FactoryError(f"every finding needs a title and a severity in {SEVERITIES}")
            if f["severity"] in ("blocker", "major") and not (f.get("detail") or f.get("description")):
                raise FactoryError(f"finding '{f['title']}' is {f['severity']} but has no concrete failure scenario in 'detail'")
        serious = [f for f in findings if f["severity"] in ("blocker", "major")]
        if v["verdict"] == "approve" and serious:
            raise FactoryError("cannot approve with blocker or major findings open")
        if v["verdict"] == "changes_requested" and not findings:
            raise FactoryError("changes_requested needs at least one finding")
        if not v.get("summary"):
            raise FactoryError("verdict needs a summary")
        if criteria is not None:
            got = v.get("criteria")
            if not isinstance(got, list) or len(got) != len(criteria):
                raise FactoryError(f"code review needs a 'criteria' list with one entry per acceptance criterion "
                                   f"({len(criteria)}), in plan order")
            for i, c in enumerate(got):
                if not isinstance(c, dict) or c.get("status") not in CRITERION_STATES or not c.get("evidence"):
                    raise FactoryError(f"criterion {i + 1} needs a status in {CRITERION_STATES} and evidence "
                                       "(the test or code that shows it)")
                c["criterion"] = criteria[i]
            if v["verdict"] == "approve" and any(c["status"] != "met" for c in got):
                raise FactoryError("cannot approve while an acceptance criterion is unmet or untested")
        return v

    def plan_review(self, spec_hash: str, raw: str):
        with self.locked():
            current = self.spec_hash()
            if current is None:
                raise FactoryError("no spec to review")
            if len(spec_hash) < 8 or not current.startswith(spec_hash):
                raise FactoryError(f"spec changed or hash wrong; current is {current[:8]}")
            v = self.parse_verdict(raw)
            v.update(spec_hash=current, ts=now())
            hist = self.data("plan-reviews.json", [])
            hist.append(v)
            write_json(self.art / "plan-reviews.json", hist)
        self.event("plan_review", f"{v['verdict']} ({len(v['findings'])} findings)")

    def review(self, reviewer: str, commit: str, raw: str):
        if reviewer not in REVIEWERS:
            raise FactoryError(f"reviewer must be one of {REVIEWERS}")
        self._refuse_if_rerouted()
        head = self.head()
        if len(commit) < 8 or not head.startswith(commit):
            raise FactoryError(f"review is for {commit[:8]} but HEAD is {head[:8]}; review again")
        if self.dirty():
            raise FactoryError("worktree has uncommitted changes; a review must cover a clean commit")
        v = self.parse_verdict(raw, self.acceptance() if reviewer == "code" else None)
        v.update(reviewer=reviewer, sha=head, ts=now(), at=time.time())
        write_json(self.art / "reviews" / f"{head[:12]}-{reviewer}.json", v)
        self.event("review", f"{reviewer}: {v['verdict']} @ {head[:8]}")

    def reviews_at(self, head: str) -> dict:
        out = {}
        for r in REVIEWERS:
            v = read_json(self.art / "reviews" / f"{head[:12]}-{r}.json")
            if v:
                out[r] = v
        return out

    def triage(self) -> dict:
        """Which reviewers are required, decided from the diff rather than by the builder."""
        cfg = self.store.config()["jvm_review"]
        files = self.changed_files()
        reasons = []
        if self.data("plan.json", {}).get("needs_jvm_review"):
            reasons.append("planner flagged the change as performance sensitive")
        for f in files:
            name = f.rsplit("/", 1)[-1]
            if any(fnmatch.fnmatch(name, g) for g in cfg["always_files"]):
                reasons.append(f"JVM config file changed: {f}")
            if any(fnmatch.fnmatch(f, g) for g in cfg["path_globs"]):
                reasons.append(f"hot path changed: {f}")
        span = self.span()
        diff = git(["diff", "-U0", span, "--",
                    "*.java", "*.kt", "*.scala", "*.gradle", "*.kts", "pom.xml", "*.vmoptions"], self.wt)
        added = "\n".join(l[1:] for l in diff.splitlines()
                          if l.startswith("+") and not l.startswith("+++")
                          and not l[1:].lstrip().startswith(("import ", "//", "*")))
        hits = [p for p in cfg["content_signals"] if re.search(p, added)]
        if hits:
            reasons.append("added lines match performance signals: " + ", ".join(hits[:4]))
        planned = self.data("plan.json", {}).get("touched_paths", [])
        # The quick lane has no plan to drift from.
        drift = [] if self.lane == "quick" else [f for f in files if not any(path_matches(f, p) for p in planned)]
        # Security: decided from the diff alone. Renames count as delete plus add, so a file moved
        # out of a security path still matches its old path; only added lines are scanned.
        sec_cfg = self.store.config()["routing"]["security_review"]
        security = []
        # --text and --no-textconv: a binary or -diff attribute (even one the change adds in
        # .gitattributes) or a textconv driver cannot hide content. raw: a lone CR is not a line break.
        sec_added = added_lines(git(["diff", "-U0", "--no-renames", "--no-color", "--no-ext-diff", "--text",
                                     "--no-textconv", span], self.wt, raw=True))
        sec_hits = [p for p in sec_cfg["content_signals"] if re.search(p, sec_added)]
        if sec_hits:
            security.append("added lines match security signals: " + ", ".join(sec_hits[:4]))
        sec_paths = [p for p in git(["diff", "--name-only", "-z", "--no-renames", span], self.wt, raw=True).split("\0")
                     if p]
        for f in sec_paths:
            # Case-insensitive, as on macOS and Windows checkouts: .CLAUDE/ is written into .claude/.
            if any(path_matches(f.lower(), g.lower()) for g in sec_cfg["path_globs"]):
                security.append(f"security path changed: {f}")
        required = ["code"] + (["security"] if security else []) + (["jvm"] if reasons else [])
        return {"required": required, "jvm_reasons": reasons[:6], "security_reasons": security[:6],
                "files": files, "outside_plan": drift}

    def quick_lane(self) -> dict:
        """Whether the change qualifies for the quick lane, decided from `git diff base_sha..HEAD` alone.

        One reason per broken limit: too many changed lines, each changed risk path, and each
        dependency file with added lines. A rename counts as delete plus add, so a file moved out
        of a risk path still matches its old path. Binary files count 0 lines but are still matched.
        """
        cfg = self.store.config()["routing"]["quick_lane"]
        limit = cfg["max_changed_lines"]
        out = git(["diff", "--numstat", "-z", "--no-renames", self.span()], self.wt)
        rows = parse_numstat(out)
        changed = sum((added or 0) + (removed or 0) for added, removed, _ in rows)
        reasons = []
        if changed > limit:
            reasons.append(f"{changed} changed lines, over the limit of {limit}")
        for _, _, f in rows:
            if any(path_matches(f, p) for p in cfg["risk_paths"]):
                reasons.append(f"risk path changed: {f}")
        for added, _, f in rows:
            name = f.rsplit("/", 1)[-1]
            if (added is None or added > 0) and any(fnmatch.fnmatch(name, g) or path_matches(f, g)
                                                    for g in cfg["dependency_files"]):
                reasons.append(f"new dependency: lines added to {f}")
        return {"eligible": not reasons, "reasons": reasons, "changed_lines": changed, "max_changed_lines": limit}

    # verification ----------------------------------------------------------
    def verification(self, head: str):
        return read_json(self.art / "verify" / f"{head[:12]}.json")

    def verify_selection(self, cfg: dict) -> dict:
        """Which verify commands run on this diff, decided by the CLI. A command with `paths` runs only
        when a changed file matches one; plain strings always run. Everything runs for an epic's last
        item, for a diff touching a routing.quick_lane.risk_paths entry, and when nothing would."""
        entries, files = verify_entries(cfg), self.changed_files()
        everything = []
        risky = [f for f in files if any(path_matches(f, p) for p in cfg["routing"]["quick_lane"]["risk_paths"])]
        if risky:
            everything.append("risk path changed: " + ", ".join(risky[:4]))
        if any(e["paths"] for e in entries) and self.last_epic_item():
            everything.append(f"last item of epic {self.meta['epic']}")
        chosen, skipped = [], []
        for e in entries:
            hit = not e["paths"] or any(path_matches(f, g) for f in files for g in e["paths"])
            (chosen if hit or everything else skipped).append(e)
        if not chosen:
            everything.append("no command's paths match the diff")
            chosen, skipped = entries, []
        return {"run": chosen, "skipped": skipped, "files": files,
                "mode": "all" if not skipped else "diff", "reasons": everything}

    def last_epic_item(self) -> bool:
        """True for an epic item when every other item of its epic is merged or cancelled."""
        if not (self.meta.get("epic") and self.meta.get("item")):
            return False
        try:
            items = Epic(self.store, self.meta["epic"]).items()
        except FactoryError:
            return False
        return all(i["state"] in ("merged", "cancelled") for i in items if i["key"] != self.meta["item"])

    @contextlib.contextmanager
    def verify_slot(self, cfg: dict, head: str):
        """One of `verify_concurrency` slots, so parallel runs do not all build at once. While every
        slot is taken the run shows as queued for verify."""
        slots = cfg["verify_concurrency"] or max(1, (os.cpu_count() or 4) // 4)
        marker, since = self.dir / "verifying.json", now()
        while True:
            for i in range(slots):
                stack = contextlib.ExitStack()
                try:
                    # Held for as long as verify runs; broken only when its process is gone.
                    stack.enter_context(self.store.lock(f"verify-slot-{i}", timeout=0, stale=float("inf")))
                except FactoryError:
                    continue
                with stack:
                    yield i
                return
            write_json(marker, {"queued": True, "since": since, "sha": head, "slots": slots, "pid": os.getpid()})
            time.sleep(1.0)

    def verify(self) -> dict:
        self._refuse_if_rerouted()
        cfg = self.store.config()
        limit = cfg["verify_timeout_seconds"]
        if not cfg["verify"]:
            raise FactoryError(f"no verify commands configured in {CONFIG_PATH}")
        if self.dirty():
            raise FactoryError("commit or discard changes before verifying")
        head = self.head()
        chosen = self.verify_selection(cfg)
        files = chosen["files"]
        dirs = sorted({f.rsplit("/", 1)[0] if "/" in f else "." for f in files})
        values = {"{changed_files}": " ".join(shlex.quote(f) for f in files) or "''",
                  "{changed_dirs}": " ".join(shlex.quote(d) for d in dirs) or "''"}
        results, log = [], []
        if chosen["skipped"]:
            log.append("skipped, the diff does not touch their paths: "
                       + "; ".join(f"{e['cmd']} ({', '.join(e['paths'])})" for e in chosen["skipped"]) + "\n")
        if chosen["reasons"]:
            log.append("every command runs: " + "; ".join(chosen["reasons"]) + "\n")
        marker = self.dir / "verifying.json"
        try:
            with self.verify_slot(cfg, head):
                since = now()
                for e in chosen["run"]:
                    cmd = e["cmd"]
                    for k, v in values.items():
                        cmd = cmd.replace(k, v)
                    write_json(marker, {"cmd": e["cmd"], "since": since, "sha": head, "pid": os.getpid()})
                    started = time.time()
                    code, output = run_shell(cmd, self.wt, limit)
                    results.append({"cmd": e["cmd"], "exit": code, "seconds": round(time.time() - started, 1)})
                    log.append(f"$ {cmd}\n{output[-12000:]}\n[exit {code}]\n")
                    if code != 0:
                        break
        finally:
            with contextlib.suppress(FileNotFoundError):
                marker.unlink()
        passed = all(r["exit"] == 0 for r in results)
        if self.dirty():
            passed = False
            log.append("verify commands left tracked or unignored files modified:\n" + "\n".join(self.dirty()))
        rec = {"sha": head, "passed": passed, "results": results, "ts": now(), "at": time.time(),
               "selection": {"mode": chosen["mode"], "reasons": chosen["reasons"],
                             "skipped": [e["cmd"] for e in chosen["skipped"]]}}
        with self.locked():
            write_json(self.art / "verify" / f"{head[:12]}.json", rec)
            write_text(self.art / "verify" / f"{head[:12]}.log", "\n".join(log))
        self.event("verify", f"{'passed' if passed else 'FAILED'} @ {head[:8]}")
        return rec

    def failed_shas(self) -> set:
        bad = set()
        for p in (self.art / "verify").glob("*.json"):
            v = read_json(p)
            if not v["passed"]:
                bad.add(v["sha"])
        for p in (self.art / "reviews").glob("*.json"):
            v = read_json(p)
            if v["verdict"] == "changes_requested" and not v.get("carried_from"):
                bad.add(v["sha"])
        return bad

    # human input -----------------------------------------------------------
    def feedback(self, target: str, text: str):
        if not text.strip():
            raise FactoryError("feedback is empty")
        target = "code" if target == "pr" else target
        with self.locked():
            items = self.data("feedback.json", [])
            if target == "plan":
                key = self.spec_hash()
            elif target == "code":
                if not self.data("build.json"):
                    raise FactoryError("there is no build yet; give feedback on the plan instead")
                key = self.head()
            else:
                raise FactoryError("target must be plan or code")
            if key is None:
                raise FactoryError("nothing to give feedback on yet")
            items.append({"target": target, "key": key, "text": text, "ts": now()})
            write_json(self.art / "feedback.json", items)
        self.event("feedback", f"{target}: {text}")

    def open_feedback(self, target: str, key: str):
        targets = ("code", "pr") if target == "code" else (target,)
        return [f["text"] for f in self.data("feedback.json", []) if f["target"] in targets and f["key"] == key]

    def approvals(self, stage=None, key=None) -> list[dict]:
        return [a for a in self.data("approvals.json", [])
                if (stage is None or a["stage"] in ((stage,) if isinstance(stage, str) else stage))
                and (key is None or a["key"] == key)]

    # stall detection -----------------------------------------------------------
    def attempts(self, agent: str) -> tuple[int, str]:
        """How often `agent` started since the run last made progress, and when that was."""
        n, since = 0, self.meta["created"]
        for e in reversed(self.events()):
            if e["kind"] in PROGRESS:
                since = e["ts"]
                break
            if e["kind"] == "agent_started" and e.get("detail") == agent:
                n += 1
        return n, since

    def relaunches(self) -> tuple[int, str]:
        """How often the autopilot resumed this run's session since the run last made progress."""
        n, since = 0, self.meta["created"]
        for e in reversed(self.events()):
            if e["kind"] in PROGRESS:
                since = e["ts"]
                break
            if e["kind"] == "relaunched":
                n += 1
        return n, since

    @property
    def autopilot(self) -> bool:
        """True when the run's epic has the autopilot on: it is started and resumed without a human."""
        epic = self.meta.get("epic")
        if not epic:
            return False
        return bool((read_json(self.store.root / "epics" / epic / "epic.json") or {}).get("autopilot"))

    def review_links(self) -> dict:
        """Where a human reads what they are asked to approve: the board's plan review page and the
        spec file itself (the intake in the quick lane, which has no spec)."""
        out = board_link(self.store, self.id)
        spec = self.art / ("intake.md" if self.lane == "quick" else "spec.md")
        out["spec_path"] = str(spec) if spec.exists() else None
        return out

    # the state machine -------------------------------------------------------
    def next(self) -> dict:
        cfg = self.store.config()
        s = self._next(cfg)
        if not s.get("needs_human") and s["action"] != "stop":
            # A session the autopilot keeps resuming that never moves the run on goes to the human.
            n, since = self.relaunches()
            if n >= cfg["max_agent_attempts"]:
                key = sha(f"stalled\0session\0{since}")
                s = {**{k: s[k] for k in ("run", "worktree", "base_sha")}, "stage": "stalled", "action": "human",
                     "needs_human": True, "gate_key": key, "approval_command": f"/factory:approve {self.id} {key[:8]}",
                     "why": f"the autopilot resumed this run {n} times without it making progress; read the "
                            "session's last output, then approve to let it try again, or cancel",
                     "stalled_stage": s["stage"], "agent": "session"}
        if s.get("needs_human"):
            s.update(self.review_links())
        return s

    def _next(self, cfg: dict) -> dict:
        def step(stage, action, **kw):
            base = self.diff_base() if self.wt.exists() else self.meta["base_sha"]
            return {"run": self.id, "stage": stage, "action": action, "worktree": str(self.wt),
                    "base_sha": base, **kw}

        def gate(stage, key, why, **kw):
            return step(stage, "human", needs_human=True, why=why, gate_key=key,
                        approval_command=f"/factory:approve {self.id} {key[:8]}", **kw)

        def stalled(stage, agents):
            for a in agents:
                n, since = self.attempts(a)
                if n >= cfg["max_agent_attempts"]:
                    key = sha(f"stalled\0{a}\0{since}")
                    return gate("stalled", key, f"{a.split(':')[-1]} started {n} times without submitting anything; "
                                "read its last output, then approve to let it try again, or cancel",
                                stalled_stage=stage, agent=a)
            return None

        def agent(stage, name, **kw):
            s = step(stage, "agent", agent=name, **kw)
            s["prompt"] = self.prompt(s)
            return stalled(stage, [name]) or s

        def agents(stage, names, **kw):
            s = step(stage, "agents", agents=names, **kw)
            s["prompt"] = self.prompt(s)
            return stalled(stage, names) or s

        if self.meta.get("cancelled"):
            return step("cancelled", "stop")
        pr = self.data("pr.json")
        if pr and pr.get("merged"):
            return step("done", "stop", pr=pr)
        if not self.wt.exists():
            return step("blocked", "human", needs_human=True, why=f"worktree is missing: {self.wt}")

        # 1. discovery and the second round of user input, and 2. spec and plan review. The quick
        # lane skips both: its intake is the spec, and a diff over its limits reroutes it to full.
        # A follow-up skips both while its spec is the one it inherited, already approved and built
        # in the parent run, unless the human sent that spec back with plan feedback or its diff
        # broke a quick-lane limit (plan_required, set by reroute()).
        quick = self.lane == "quick"
        spec_hash = self.spec_hash()
        inherited = self.inherits_spec(spec_hash)
        skip_plan = quick or self.plan_inherited(spec_hash)
        marked = self.meta.get("plan_required")
        # Agent steps of a follow-up name its parent; other runs' steps are unchanged.
        fu = {"follow_up": self.follow_up} if self.follow_up else {}
        if not skip_plan:
            if self.text("discovery.md") is None:
                return agent("discovery", "factory:analyst")
            questions = self.questions()
            if questions and self.text("answers.md") is None:
                return step("awaiting_input", "ask_user", needs_human=True, questions=questions,
                            why=f"{len(questions)} question(s) from discovery")

            # 2. spec and independent plan review
            if spec_hash is None:
                return agent("spec", "factory:planner", **fu)
            reviews = self.data("plan-reviews.json", [])
            mine = [v for v in reviews if v["spec_hash"] == spec_hash]
            human_notes = self.open_feedback("plan", spec_hash)
            approved_by_human = bool(self.approvals(("awaiting_plan_approval", "plan_stuck"), spec_hash))
            if human_notes:
                return agent("spec", "factory:planner", revise=True, human_feedback=human_notes, **fu,
                             **({"plan_required": marked} if inherited and marked else {}))
            if inherited:
                # Only a marked follow-up gets here with its parent's spec: fold the request in first,
                # so plan review sees the change this run makes.
                return agent("spec", "factory:planner", revise=True, **fu, plan_required=marked)
            if not mine:
                return agent("plan_review", "factory:plan-reviewer", spec_hash=spec_hash[:8], **fu)
            if mine[-1]["verdict"] != "approve" and not approved_by_human:
                rounds = len({v["spec_hash"] for v in reviews if v["verdict"] != "approve"})
                granted = len(self.approvals("plan_stuck"))
                if rounds >= cfg["max_plan_rounds"] * (1 + granted):
                    return gate("plan_stuck", spec_hash, f"plan rejected {rounds} times; read the findings, "
                                "then approve to override the reviewer, or give feedback",
                                findings=mine[-1]["findings"])
                return agent("spec", "factory:planner", revise=True, findings=mine[-1]["findings"], **fu)
            if cfg["require_plan_approval"] and not approved_by_human:
                return gate("awaiting_plan_approval", spec_hash, "plan passed agent review; waiting for you",
                            acceptance_criteria=self.acceptance())

        # 3. ticket, once the plan is settled
        if cfg["tracker"]["provider"] != "none" and self.data("ticket.json") is None:
            return step("ticket", "command", command=f"factory ticket {self.id}")

        # 4. build. A refresh that stopped on conflicts leaves its merge open for the builder.
        if self.merging():
            conflict = self.data("refresh.json") or {}
            return agent("build", "factory:builder", reason=f"resolve the merge conflicts from refreshing onto "
                         f"origin/{self.meta['base']}", conflicted_files=conflict.get("files", []))
        dirty = self.dirty()
        head = self.head()
        build = self.data("build.json") or {}
        if build.get("key", build.get("spec_hash")) != self.build_key() or dirty:
            return agent("build", "factory:builder",
                         reason="finish, commit and report" if dirty else
                         "implement the request in the intake (quick lane, no spec)" if quick else
                         "apply the follow-up request in the intake on top of the parent run's approved spec"
                         if inherited else "implement the approved plan")
        notes = self.open_feedback("code", head)
        if notes:
            return agent("build", "factory:builder", reason="address human feedback", human_feedback=notes)
        # The base moved under the branch: merge it in before checks, review or the PR. An open PR
        # waiting for its merge is refreshed only when it would conflict.
        behind = self.refresh_needed(cfg, conflicts_only=bool(pr and pr["sha"] == head))
        if behind:
            return step("refresh", "command", command=f"factory refresh {self.id}", why=behind["reason"],
                        conflicts=behind["conflicts"], behind=behind["behind"])
        if pr and pr["sha"] == head:
            if self._has_merge_host(cfg["pr"]):
                why = ("PR is open; review and merge it on the PR host yourself, then approve or run "
                       "`factory sync`. Approval is refused until the host reports the PR as MERGED")
            else:
                why = ("PR is open; review and merge it yourself, then approve. No PR host is configured "
                       "to ask (set pr.status_command), so your approval is the record of the merge")
            return gate("awaiting_merge", head, why, pr=pr)

        # 5. deterministic verification, then the review panel
        rec = self.verification(head)
        got = self.reviews_at(head)
        dispute = self.approvals("disputed", head)
        if rec and not rec["passed"] and dispute and at(dispute[-1]) > at(rec):
            return step("verify", "command", command=f"factory verify {self.id}", rerun=True)
        overridden = {r for r, v in got.items()
                      if v["verdict"] != "approve" and dispute and at(dispute[-1]) > at(v)}
        triage = self.triage()
        missing = [r for r in triage["required"] if r not in got]
        rejected = {r: v for r, v in got.items() if v["verdict"] != "approve" and r not in overridden}
        failing = rec is not None and not rec["passed"]
        if failing or (not missing and rejected):
            evidence = at(rec) if failing else max(at(v) for v in rejected.values())
            if build.get("sha") == head and at(build) > evidence:
                what = "failing checks" if failing else "review findings"
                return gate("disputed", head, f"the builder reported on {what} without a new commit; read the "
                            "build report. Approve to " + ("re-run the checks (e.g. a flaky test)" if failing else
                            "accept its reasoning and override the review") + ", or give feedback",
                            findings=self._findings(rejected))
            failed = self.failed_shas()
            granted = len(self.approvals("fix_stuck"))
            if len(failed) >= cfg["max_fix_rounds"] * (1 + granted):
                return gate("fix_stuck", head, f"{len(failed)} commits failed verify or review; "
                            "approve to allow more rounds, or cancel")
            if failing:
                return agent("build", "factory:builder", reason="fix failing verification",
                             log=f"factory show {self.id} verify-log")
            return agent("build", "factory:builder", reason="address review findings",
                         findings=self._findings(rejected))
        if rec is None:
            return step("verify", "command", command=f"factory verify {self.id}")
        if missing:
            return agents("review", [f"factory:{r}-reviewer" for r in missing], sha=head[:12], triage=triage,
                          acceptance_criteria=self.acceptance(), **fu)
        return step("pr", "command", command=f"factory pr {self.id}", sha=head[:12])

    @staticmethod
    def _findings(rejected: dict) -> list:
        return [{"reviewer": r, **f} for r, v in rejected.items() for f in v["findings"]]

    def prompt(self, s: dict) -> str:
        """The exact prompt the orchestrator hands a subagent, so it never improvises one."""
        body = {k: v for k, v in s.items() if k not in ("prompt", "action")}
        return "\n".join([
            f"Factory run `{self.id}`. Work only inside the worktree `{self.wt}`.",
            "Your step, exactly as `factory next` decided it:",
            "```json", json.dumps(body, indent=2), "```",
            "Follow your agent instructions. Read inputs with `factory show`, submit with the factory CLI.",
        ])

    def approve(self, key: str, via: str):
        # The merge gate asks the PR host first, outside the lock: the host may take up to the
        # 2-minute provider timeout, and other writers give up on the lock after 30s.
        host, checked = None, None
        n = self.next()
        if n["stage"] == "awaiting_merge" and len(key) == 8 and n["gate_key"].startswith(key):
            host = self.merge_state()
            if host is not None and host["state"] != "MERGED":
                raise FactoryError(f"the PR host reports {host['state']}, not MERGED; merge the PR first, then "
                                   "approve again or run `factory sync` (cancel the run if it will not be merged)")
            checked = n["gate_key"]
        merged = None
        with self.locked():
            n = self.next()
            if not n.get("approval_command"):
                raise FactoryError(f"run {self.id} is not waiting for approval (stage: {n['stage']})")
            stage, full = n["stage"], n["gate_key"]
            if len(key) != 8 or not full.startswith(key):
                raise FactoryError(f"stale or wrong code; current command is: {n['approval_command']}")
            if stage == "awaiting_merge":
                if checked != full:
                    raise FactoryError("the run reached the merge gate while you were approving; "
                                       "run the approval again")
                merged = self._record_merge(host)
            approvals = self.data("approvals.json", [])
            approvals.append({"stage": stage, "key": full, "via": via, "ts": now(), "at": time.time()})
            write_json(self.art / "approvals.json", approvals)
        self.event("approved", f"{stage} by human via {via}")
        if merged is not None:
            self.event("merged", merged)
            import tracker
            tracker.on_merged(self)
        return stage

    def cancel(self, reason: str = ""):
        self.update(cancelled=now(), cancel_reason=reason)
        self.event("cancelled", reason)

    # pull request ------------------------------------------------------------
    def pr_title(self) -> str:
        t = self.data("ticket.json") or {}
        return f"{t['key']}: {self.meta['title']}" if t.get("key") else self.meta["title"]

    def pr_body(self) -> str:
        head = self.head()
        triage = self.triage()
        ticket = self.data("ticket.json") or {}
        lines = [self.text("pr-summary.md") or f"## {self.meta['title']}", ""]
        if ticket.get("key"):
            lines += [f"Ticket: [{ticket['key']}]({ticket.get('url', '')})", ""]
        lines.append("## Acceptance criteria")
        code = self.reviews_at(head).get("code", {})
        status = {c["criterion"]: c for c in code.get("criteria", [])}
        for c in self.acceptance():
            s = status.get(c)
            lines.append(f"- [{'x' if s and s['status'] == 'met' else ' '}] {c}" + (f" ({s['evidence']})" if s else ""))
        stat = self.diffstat()
        spec_hash = self.spec_hash()
        lines += ["", f"## Factory evidence (commit `{head[:12]}`)", f"- Run: `{self.id}`",
                  f"- Spec: none, quick lane; the intake is the spec (`{self.build_key()[7:15]}`)"
                  if self.lane == "quick" else
                  f"- Spec: `{spec_hash[:8]}`, inherited from run `{self.follow_up}`"
                  if self.inherits_spec(spec_hash) else f"- Spec: `{spec_hash[:8]}`",
                  f"- Size: {stat['files']} files, +{stat['added']} / -{stat['removed']} in {stat['commits']} commits"]
        for a in self.data("approvals.json", []):
            lines.append(f"- Human approval: {a['stage']} at {a['ts']}")
        rec = self.verification(head)
        for r in rec["results"]:
            lines.append(f"- Verify: `{r['cmd']}` exit {r['exit']} ({r['seconds']}s)")
        for cmd in (rec.get("selection") or {}).get("skipped", []):
            lines.append(f"- Verify: `{cmd}` skipped, the diff does not touch its paths")
        dispute = self.approvals("disputed", head)
        for name, v in self.reviews_at(head).items():
            overridden = v["verdict"] != "approve" and dispute
            minor = [f for f in v["findings"] if f["severity"] in ("minor", "nit") or overridden]
            verdict = f"{v['verdict']}, overridden by a human" if overridden else v["verdict"]
            carried = (f" (carried over from `{v['carried_from'][:12]}`: merging the base left this change "
                       "unchanged)") if v.get("carried_from") else ""
            lines.append(f"- {name} review: **{verdict}**{carried}. {v['summary']}")
            lines += [f"  - {f['severity']}: {f['title']} ({f.get('file', '')})" for f in minor]
        if "security" not in triage["required"] and "security" not in self.reviews_at(head):
            lines.append("- security review: skipped, no security signals in the diff (no security paths changed, "
                         "no added lines match subprocess, file or network I/O, hook or input-parsing signals)")
        if "jvm" not in triage["required"]:
            lines.append("- jvm review: skipped, no performance signals in the diff")
        if triage["outside_plan"]:
            lines.append("- Files changed outside the plan: " + ", ".join(triage["outside_plan"]))
        return "\n".join(lines) + "\n"

    def open_pr(self) -> dict:
        self._refuse_if_rerouted()
        n = self.next()
        if n["stage"] != "pr":
            raise FactoryError(f"gates not satisfied; run is at stage {n['stage']}")
        cfg = self.store.config()["pr"]
        head, existing = self.head(), self.data("pr.json")
        body = self.art / "pr-body.md"
        write_text(body, self.pr_body())
        provider, url = cfg["provider"], (existing or {}).get("url")
        if provider != "none":
            git(["push", "-u", "origin", self.meta["branch"]], self.wt)
        values = {"branch": self.meta["branch"], "base": self.meta["base"],
                  "title": self.pr_title(), "body_file": str(body)}
        if existing is None:
            if provider == "github":
                argv = ["gh", "pr", "create", "--head", values["branch"], "--base", values["base"],
                        "--title", values["title"], "--body-file", values["body_file"]]
                if cfg["draft"]:
                    argv.append("--draft")
                url = self._provider(argv)
            elif provider == "command":
                url = self._provider([a.format(**values) for a in cfg["command"]])
            elif provider == "manual":
                url = f"manual: open a PR for {values['branch']} using {body}"
            else:
                url = f"local branch {values['branch']}"
        elif provider == "github":
            # Keep one up-to-date description, plus a short note so reviewers see the new commit.
            self._provider(["gh", "pr", "edit", values["branch"], "--body-file", values["body_file"]])
            self._provider(["gh", "pr", "comment", values["branch"], "--body",
                            f"Factory: updated to `{head[:12]}`. Checks and reviews passed again on this commit."])
        rec = {"url": url, "sha": head, "opened": (existing or {}).get("opened", now()), "updated": now()}
        write_json(self.art / "pr.json", rec)
        self.event("pr", f"{'updated' if existing else 'opened'}: {url}")
        import tracker
        tracker.on_pr(self, rec, updated=existing is not None)
        return rec

    def _provider(self, argv) -> str:
        out = self._provider_output(argv).splitlines()
        return out[-1] if out else ""

    def _provider_output(self, argv) -> str:
        try:
            p = subprocess.run(argv, cwd=self.wt, capture_output=True, text=True,
                               encoding="utf-8", errors="replace", timeout=120)
        except FileNotFoundError:
            raise FactoryError(f"{argv[0]} is not installed or not on PATH")
        except subprocess.TimeoutExpired:
            raise FactoryError(f"{argv[0]} did not answer within 2 minutes")
        if p.returncode != 0:
            raise FactoryError(f"{argv[0]} failed: {p.stderr.strip() or p.stdout.strip()}")
        return p.stdout.strip()

    # merge state -------------------------------------------------------------
    @staticmethod
    def _has_merge_host(cfg: dict) -> bool:
        """Whether the factory can ask the PR host about a merge. `cfg` is the `pr` section."""
        return bool(cfg["status_command"]) or cfg["provider"] == "github"

    def _merge_argv(self, cfg: dict):
        """The command that asks the PR host for merge state, or None when there is no host."""
        if not self._has_merge_host(cfg):
            return None
        branch = self.meta["branch"]
        if not cfg["status_command"]:
            return ["gh", "pr", "view", branch, "--json", "state,mergedAt"]
        try:
            return [a.format(branch=branch) for a in cfg["status_command"]]
        except (KeyError, IndexError, ValueError, AttributeError) as e:
            raise FactoryError(f"pr.status_command: only the {{branch}} placeholder is allowed; "
                               f"write a literal brace as {{{{ or }}}} ({type(e).__name__}: {e})")

    def merge_state(self) -> dict | None:
        """One call to the PR host: {"state", "merged_at"}, or None when there is no host to ask.
        The only place merge state is read from a host. Never merges anything."""
        argv = self._merge_argv(self.store.config()["pr"])
        if argv is None:
            return None
        return parse_merge_state(self._provider_output(argv))

    def _record_merge(self, host: dict | None) -> str | None:
        """Store the merge in pr.json and return the `merged` event detail, or None if it is
        already recorded. `host` is merge_state()'s answer (MERGED), or None when there is no host."""
        with self.locked():
            pr = self.data("pr.json")
            if pr.get("merged"):
                return None
            merged_at = (host or {}).get("merged_at")
            pr["merged"] = merged_at or now()
            write_json(self.art / "pr.json", pr)
        if host is None:
            return "no PR host to ask; the human approval confirmed the merge"
        if merged_at:
            return f"confirmed by PR host, merged at {merged_at}"
        return "confirmed by PR host; it gave no merge time, so the time the factory saw the merge was recorded"

    def sync(self) -> bool:
        """Ask the PR host whether the PR is merged. Never merges anything."""
        pr = self.data("pr.json")
        if not pr or pr.get("merged"):
            return False
        host = self.merge_state()
        if host is None or host["state"] != "MERGED":
            return False
        detail = self._record_merge(host)
        if detail is None:
            return False
        self.event("merged", detail)
        import tracker
        tracker.on_merged(self)
        return True

    def clean(self):
        """Remove a finished run's worktree. Its records stay for the audit trail."""
        stage = self.next()["stage"]
        if stage not in ("done", "cancelled"):
            raise FactoryError(f"run is at {stage}; only merged or cancelled runs are cleaned up")
        if self.wt.exists():
            git(["worktree", "remove", str(self.wt)], self.store.main)
        self.update(cleaned=now())
        self.event("cleaned", str(self.wt))

    def summary(self) -> dict:
        n = self.next()
        head = self.head() if self.wt.exists() else None
        triage = stat = quick = None
        if head and head != self.diff_base():
            triage, stat, quick = self.triage(), self.diffstat(), self.quick_lane()
        plan_reviews = self.data("plan-reviews.json", [])
        events = self.events(limit=40)
        return {
            **{k: self.meta.get(k) for k in ("id", "title", "branch", "worktree", "epic", "item", "created")},
            "lane": self.lane, "follow_up": self.follow_up, "head": head,
            "next": n, "stage": n["stage"], "needs_human": bool(n.get("needs_human")),
            "plan_review": plan_reviews[-1] if plan_reviews else None,
            "verify": self.verification(head) if head else None,
            "reviews": self.reviews_at(head) if head else {},
            "triage": triage, "diffstat": stat, "quick_lane": quick, "pr": self.data("pr.json"),
            "ticket": self.data("ticket.json") or ({"key": self.meta["ticket"], "pending": True} if self.meta.get("ticket") else None),
            "events": events,
            "active_agents": list(read_json(self.dir / "active.json", {}).values()),
            "last_activity": max(filter(None, [events[-1]["ts"] if events else None,
                                               (read_json(self.dir / "heartbeat.json") or {}).get("ts")]),
                                 default=self.meta["created"]),
            "artifacts": sorted(p.name for p in self.art.iterdir() if p.is_file()),
        }


def at(record: dict) -> float:
    """Precise time a piece of evidence was recorded. Records from older versions count as earliest."""
    return float((record or {}).get("at") or 0)


def run_shell(cmd: str, cwd: Path, timeout: int) -> tuple[int, str]:
    """Run a verify command with a hard time limit that also kills its child processes."""
    p = subprocess.Popen(cmd, shell=True, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                         text=True, encoding="utf-8", errors="replace", start_new_session=os.name != "nt")
    try:
        out, _ = p.communicate(timeout=timeout)
        return p.returncode, out or ""
    except subprocess.TimeoutExpired:
        with contextlib.suppress(ProcessLookupError, PermissionError, AttributeError):
            os.killpg(p.pid, signal.SIGKILL)
        p.kill()
        out, _ = p.communicate()
        return 124, (out or "") + f"\n[factory: killed after {timeout}s; raise verify_timeout_seconds if this is expected]"


# --------------------------------------------------------------------------- paths
def path_matches(path: str, pattern: str) -> bool:
    pattern = pattern.rstrip("/")
    return path == pattern or path.startswith(pattern + "/") or fnmatch.fnmatch(path, pattern)


def parse_numstat(out: str) -> list[tuple[int | None, int | None, str]]:
    """Records of `git diff --numstat -z --no-renames`: (added, removed, path); None for a binary file."""
    rows = []
    for record in out.split("\0"):
        parts = record.split("\t", 2)
        if len(parts) != 3:
            continue
        added, removed, path = parts
        rows.append((None if added == "-" else int(added), None if removed == "-" else int(removed), path))
    return rows


def added_lines(diff: str) -> str:
    """Added lines of a `git diff -U0`, without their leading `+`, joined by newlines.

    Only `+` lines inside a hunk count: `diff --git` ends a hunk and `@@` starts one, so a
    `+++ b/path` header is never content, while an added line whose text starts with `++` is.
    Lines split on "\n" only: a CR, form feed or Unicode line break inside a line stays part of it.
    """
    out, in_hunk = [], False
    for line in diff.split("\n"):
        if line.startswith("diff --git"):
            in_hunk = False
        elif line.startswith("@@"):
            in_hunk = True
        elif in_hunk and line.startswith("+"):
            out.append(line[1:])
    return "\n".join(out)


def merge_tree(a: str, b: str, cwd) -> list[str] | None:
    """Files that would conflict if commits a and b were merged, without touching any checkout
    (`git merge-tree --write-tree`, git 2.38 or later). [] merges cleanly; None when git cannot say."""
    p = subprocess.run(["git", "merge-tree", "--write-tree", "--name-only", "--no-messages", a, b], cwd=cwd,
                       capture_output=True, text=True, encoding="utf-8", errors="replace",
                       env={**os.environ, "GIT_OPTIONAL_LOCKS": "0"})
    if p.returncode == 0:
        return []
    if p.returncode != 1:
        return None
    lines = [l for l in p.stdout.splitlines()[1:] if l.strip()]
    return list(dict.fromkeys(lines))


def git_supports_merge_tree() -> bool:
    m = re.search(r"(\d+)\.(\d+)", git(["--version"], check=False))
    return bool(m) and (int(m[1]), int(m[2])) >= (2, 38)


def exclusive_hits(touches: list[str], exclusive: list[str]) -> set[str]:
    """The exclusive globs an item's `touches` reach: a touched path inside one (or matching it), or
    one inside a touched directory. A `touches` of services/ reaches services/db/migrations/ but not
    a lockfile glob such as *package-lock.json."""
    out: set[str] = set()
    for g in exclusive:
        lit = re.split(r"[*?\[]", g)[0].rstrip("/")
        for t in touches:
            t = t.rstrip("/")
            if path_matches(t, g) or (lit and path_matches(lit, t)):
                out.add(g)
    return out


def paths_overlap(a: list[str], b: list[str]) -> bool:
    def prefix(p):
        return re.split(r"[*?\[]", p)[0].rstrip("/")
    for x in a:
        for y in b:
            px, py = prefix(x), prefix(y)
            if not px or not py or px == py or px.startswith(py + "/") or py.startswith(px + "/"):
                return True
    return False


# --------------------------------------------------------------------------- epics
class Epic:
    def __init__(self, store: Store, epic_id: str):
        if not re.fullmatch(r"epic-[a-z0-9-]+", epic_id or ""):
            raise FactoryError(f"invalid epic id: {epic_id!r}")
        self.store, self.id = store, epic_id
        self.dir = store.root / "epics" / epic_id
        self.meta = read_json(self.dir / "epic.json")
        if self.meta is None:
            raise FactoryError(f"unknown epic: {epic_id}")

    @classmethod
    def create(cls, store: Store, title: str, intake: str) -> "Epic":
        with store.lock("create"):
            eid = store.new_id("epic", title)
            d = store.root / "epics" / eid
            write_json(d / "epic.json", {"id": eid, "title": title, "created": now(),
                                         "plan": None, "approved": None, "runs": {}, "ticket": None})
            write_text(d / "intake.md", intake.strip() + "\n")
        return cls(store, eid)

    @classmethod
    def all(cls, store: Store):
        base = store.root / "epics"
        if not base.exists():
            return []
        return [cls(store, p.name) for p in sorted(base.iterdir()) if (p / "epic.json").exists()]

    def save(self):
        write_json(self.dir / "epic.json", self.meta)

    def reload(self):
        self.meta = read_json(self.dir / "epic.json")

    def plan_hash(self):
        return sha(json.dumps(self.meta["plan"], sort_keys=True)) if self.meta["plan"] else None

    def submit_plan(self, raw: str):
        plan = json.loads(raw)
        items = plan.get("items") if isinstance(plan, dict) else None
        if not items:
            raise FactoryError("epic plan needs a non-empty items list")
        keys = [i.get("key") for i in items]
        if len(set(keys)) != len(keys) or not all(k and re.fullmatch(r"[a-z0-9-]+", k) for k in keys):
            raise FactoryError("item keys must be unique, lower-case, digits and dashes")
        for i in items:
            for field in ("title", "description", "touches", "acceptance_criteria"):
                if not i.get(field):
                    raise FactoryError(f"item {i['key']} is missing {field}")
            if not isinstance(i["touches"], list) or not all(isinstance(t, str) and t for t in i["touches"]):
                raise FactoryError(f"item {i['key']}: touches must be a list of paths")
            if i.get("lane", "full") not in LANES:
                raise FactoryError(f"item {i['key']}: lane must be full or quick")
            if i.get("lane") == "quick":
                crit = i["acceptance_criteria"]
                if not isinstance(crit, list) or not all(isinstance(c, str) and c.strip() for c in crit) or len(crit) > 15:
                    raise FactoryError(f"item {i['key']} is in the quick lane, so it needs 1 to 15 concrete "
                                       "acceptance criteria")
            unknown = [d for d in i.setdefault("depends_on", []) if d not in keys]
            if unknown:
                raise FactoryError(f"item {i['key']} depends on unknown items {unknown}")
        deps = {i["key"]: set(i["depends_on"]) for i in items}
        done: set = set()
        while len(done) < len(deps):
            ready = [k for k, d in deps.items() if k not in done and d <= done]
            if not ready:
                raise FactoryError(f"dependency cycle among {sorted(set(deps) - done)}")
            done.update(ready)
        with self.store.lock(self.id):
            self.reload()
            for k, run_id in list(self.meta["runs"].items()):
                if self.store.run(run_id).meta.get("cancelled"):
                    del self.meta["runs"][k]      # a cancelled item may be re-planned
            started = set(self.meta["runs"])
            old = {i["key"]: i for i in (self.meta["plan"] or {}).get("items", [])}
            new = {i["key"]: i for i in items}
            for k in started:
                if new.get(k) != old.get(k):
                    raise FactoryError(f"item {k} has already started and cannot be changed or removed")
            self.meta.update(plan=plan, approved=None)
            self.save()

    def approve(self, key: str, via: str):
        h = self.plan_hash()
        if not h or len(key) != 8 or not h.startswith(key):
            raise FactoryError("stale or wrong code for this epic")
        with self.store.lock(self.id):
            self.reload()
            self.meta["approved"] = {"hash": h, "via": via, "ts": now()}
            self.save()
        return "epic_plan"

    def approved(self) -> bool:
        return bool(self.meta["approved"]) and self.meta["approved"]["hash"] == self.plan_hash()

    def set_autopilot(self, on: bool):
        """Let `factory autopilot` start this epic's ready items and resume its runs. It never
        approves, merges or answers anything."""
        with self.store.lock(self.id):
            self.reload()
            self.meta["autopilot"] = bool(on)
            self.save()

    def items(self) -> list[dict]:
        cfg = self.store.config()["epic"]
        out, state, runs = [], {}, {}
        plan = (self.meta["plan"] or {}).get("items", [])
        for i in plan:
            run_id = self.meta["runs"].get(i["key"])
            st, stage, needs, last = "pending", None, False, None
            if run_id:
                run = runs[i["key"]] = self.store.run(run_id)
                n = run.next()
                stage, needs = n["stage"], bool(n.get("needs_human"))
                st = {"done": "merged", "cancelled": "cancelled", "awaiting_merge": "pr_open"}.get(stage, "active")
                last = (run.events(limit=1) or [{}])[-1].get("ts")
            state[i["key"]] = st
            out.append({**i, "run": run_id, "state": st, "stage": stage, "needs_human": needs,
                        "lane": i.get("lane", "full"), "last_activity": last})
        busy = [i for i in out if i["state"] in ("active", "pr_open")]
        exclusive = cfg["exclusive_paths"]
        hits = {}
        if not cfg["hold_on_overlap"] and exclusive and busy:
            for i in out:
                hits[i["key"]] = exclusive_hits(i["touches"], exclusive)
            for b in busy:
                run = runs[b["key"]]
                with contextlib.suppress(FactoryError):
                    if run.wt.exists():
                        hits[b["key"]] |= {g for f in run.changed_files() for g in exclusive if path_matches(f, g)}
        for i in out:
            if i["state"] != "pending":
                continue
            waiting = [d for d in i["depends_on"] if state[d] != "merged"]
            if cfg["hold_on_overlap"]:
                clash, on = [b["key"] for b in busy if paths_overlap(i["touches"], b["touches"])], []
            else:
                pairs = [(b["key"], hits[i["key"]] & hits[b["key"]]) for b in busy] if hits else []
                clash = [k for k, shared in pairs if shared]
                on = sorted({g for _, shared in pairs for g in shared})
            if waiting:
                i.update(state="waiting", blocked_by=waiting)
            elif clash:
                i.update(state="held", blocked_by=clash, **({"held_on": on} if on else {}))
            else:
                i["state"] = "ready"
        return out

    def dispatch(self, limit=None, fetch=True) -> list:
        """Create runs for ready items, respecting dependencies, file overlap and WIP limit."""
        if not self.approved():
            raise FactoryError(f"epic plan is not approved: /factory:approve {self.id} "
                               f"{(self.plan_hash() or '????????')[:8]}")
        cap = self.store.config()["epic"]["max_active"]
        created = []
        with self.store.lock(f"{self.id}-dispatch", timeout=120):
            self.reload()
            while True:
                items = self.items()
                active = sum(1 for i in items if i["state"] in ("active", "pr_open"))
                ready = [i for i in items if i["state"] == "ready"]
                if not ready or active >= cap or (limit and len(created) >= limit):
                    return created
                i = ready[0]
                intake = "\n".join([
                    f"# {i['title']}", "", i["description"], "", "## Acceptance criteria",
                    *[f"- {c}" for c in i["acceptance_criteria"]], "", "## Expected to touch",
                    *[f"- {p}" for p in i["touches"]], "", "## Epic context",
                    f"Part of epic {self.id}: {self.meta['title']}.",
                    self.meta["plan"].get("contracts", ""),
                    "Items already merged: " + (", ".join(x["key"] for x in items if x["state"] == "merged") or "none"),
                    "Stay inside this item. Other items are delivered by other runs.",
                ])
                run = self.store.create_run(i["title"], intake, epic=self.id, item=i["key"], fetch=fetch,
                                            lane=i.get("lane", "full"))
                with self.store.lock(self.id):
                    self.reload()
                    self.meta["runs"][i["key"]] = run.id
                    self.save()
                created.append(run)

    def summary(self) -> dict:
        items = self.items()
        merged = sum(1 for i in items if i["state"] == "merged")
        h = self.plan_hash()
        return {"id": self.id, "title": self.meta["title"], "items": items, "merged": merged,
                "total": len(items), "approved": self.approved(), "ticket": self.meta.get("ticket"),
                "autopilot": bool(self.meta.get("autopilot")),
                "max_active": self.store.config()["epic"]["max_active"],
                "active": sum(1 for i in items if i["state"] in ("active", "pr_open")),
                "needs_you": sum(1 for i in items if i["needs_human"]),
                "approval_command": f"/factory:approve {self.id} {h[:8]}" if h and not self.approved() else None,
                "contracts": (self.meta["plan"] or {}).get("contracts", "")}


def predict_conflicts(store: Store, write=True) -> dict:
    """Pairs of active runs whose branches would conflict if both merged, by `git merge-tree` on the
    branch heads (no checkout is touched). Read-only towards the runs: nothing is held or blocked.
    Written to conflicts.json for the board, with the heads it was computed for."""
    heads = {}
    for r in store.runs():
        pr = r.data("pr.json") or {}
        if r.meta.get("cancelled") or pr.get("merged"):
            continue
        head = git(["rev-parse", "-q", "--verify", f"refs/heads/{r.meta['branch']}"], store.main, check=False)
        if head and head != r.meta["base_sha"]:
            heads[r.id] = head
    pairs, ids = [], sorted(heads)
    supported = git_supports_merge_tree()
    for i, a in enumerate(ids if supported else []):
        for b in ids[i + 1:]:
            files = merge_tree(heads[a], heads[b], store.main)
            if files:
                pairs.append({"a": a, "b": b, "files": files[:20], "heads": {a: heads[a], b: heads[b]}})
    rec = {"ts": now(), "supported": supported, "pairs": pairs}
    if write:
        write_json(store.root / "conflicts.json", rec)
    return rec


def conflicts_for(rec: dict | None, run_id: str, head: str | None) -> list[dict]:
    """A run's predicted conflicts from a conflicts.json record, only while its head is the one checked."""
    out = []
    for p in (rec or {}).get("pairs", []):
        if run_id in (p.get("a"), p.get("b")) and head and p.get("heads", {}).get(run_id) == head:
            out.append({"with": p["b"] if p["a"] == run_id else p["a"], "files": p.get("files", [])})
    return out


def board_link(store: Store, run_id: str) -> dict:
    """The board's plan review page for a run. Uses the dashboard serving this repository when one is
    running (it records its port and repository order in dashboard.json), else the default port."""
    rec = read_json(store.root / "dashboard.json") or {}
    pid, port = rec.get("pid"), rec.get("port")
    running = isinstance(pid, int) and isinstance(port, int) and pid_alive(pid)
    repos = rec.get("repos") if running and isinstance(rec.get("repos"), list) else []
    ri = repos.index(str(store.main)) if str(store.main) in repos else 0
    url = (f"http://127.0.0.1:{port if running else DASHBOARD_PORT}/"
           f"#open=card:{ri}:{run_id}&doc=spec.md&mode=review")
    out = {"review_url": url, "board_running": running}
    if not running:
        out["board_command"] = "factory dashboard --detach"
    return out


def approve_any(store: Store, target: str, key: str, via: str) -> str:
    if target.startswith("epic-") and (store.root / "epics" / target).exists():
        return Epic(store, target).approve(key, via)
    return store.run(target).approve(key, via)


def launch_command(run: Run) -> list[str]:
    return ["claude", "--bg", "--name", f"factory-{run.id}", f"/factory:run {run.id}"]
