# karkhana: a software factory for Claude Code

A Claude Code plugin that takes a feature from request to a reviewed pull request and a Jira ticket: discovery, spec, independent plan review, your approval, build, verification, a review panel, then a draft PR that waits for people. Many factories run in parallel, epics split into several runs, and a live board shows all of it.

## How it works

```
you: /factory:run "..."                                   orchestrator = your session
        |
   analyst --(questions with options)--> YOU answer
        |
   planner <----------------- changes requested ---+
        |                                          |
   plan-reviewer ----------------------------------+      max 3 rounds, then you
        |
   YOU approve the plan        /factory:approve <run> <code>
        |
   factory ticket  ->  Jira issue created or linked, moved to In Progress
        |
   builder <------------------------------------------+
        |                                             |
   factory verify (your real build, run by code)  ----+   max 3 rounds, then you
        |                                             |
   code + security* + jvm* reviewers, in parallel ----+   builder may dispute: you decide
        |
   factory pr  ->  draft PR, ticket In Review  ->  HUMANS review and merge  ->  ticket Done

   * security and jvm reviews only when the diff calls for them (jvm also when the plan does)
```

Small changes can skip the spec in the quick lane, and a follow-up can reuse a merged run's approved spec: see [Lanes and routing](#lanes-and-routing).

### The decisions that matter

| Decision | Why |
|---|---|
| `factory next` decides the next step, not the model | Stages are derived from recorded evidence, so a dead session resumes correctly and no step can be skipped by persuasion. The orchestrator can run on a cheap model because it only follows instructions. |
| Each agent step carries its exact prompt | The orchestrator passes `prompt` verbatim. It never paraphrases or adds opinions. |
| Handoffs are files, not chat | Subagents start with no history, read artifacts with `factory show` and submit through the CLI. |
| The CLI enforces a quality floor | A spec without Goal, Non-goals, Design, Tasks and Test plan is refused. A blocker without a failure scenario is refused. The code reviewer must give evidence for every acceptance criterion before it can approve. |
| Approvals bind to a hash, reviews bind to a commit | Edit the spec and its approval is void. Push a new commit and every review is stale. |
| Verification is run by the CLI | "Tests pass" is an exit code with a time limit, not an agent's claim. |
| No silent loops | An agent that keeps starting without submitting, or a builder that disputes findings without changing code, goes to you with the evidence. |
| Reviewers cannot fix, the builder cannot review | Hooks restrict who can submit what, who can write where, and stop history rewrites. |
| One factory = one git worktree + one session | Parallel runs never share a checkout. |
| State lives in `<repo>/.git/factory/` | Shared by all worktrees, never committed. `events.jsonl` per run is an audit trail. |

## Install

Needs git, Python 3.9+ as `python3`, a recent Claude Code, and `gh` if you use GitHub.

```
/plugin marketplace add /absolute/path/to/karkhana
/plugin install factory@factory-local
```

Install it (rather than only `--plugin-dir`) so background sessions load it too. Then, in your repository:

```
/factory:init
```

It writes `.claude/factory.json`, proposes verification commands from your build and CI, sets up pull requests and Jira, and runs `factory doctor`. Merge `examples/settings.json` into committed or user settings so factories are not stopped by permission prompts.

## Use

| Command | Does |
|---|---|
| `/factory:run <description>` | Start a feature. Mention a ticket key (`PRICE-123`) to link that ticket instead of creating one. |
| `/factory:run <run-id>` | Resume a run. |
| `/factory:run <description>`, asking for the quick lane | Start a small change with `--quick`: no spec or plan gates. The description needs an `## Acceptance criteria` list. See [Lanes and routing](#lanes-and-routing). |
| `/factory:run` asking to follow up `<run-id>` | Start a follow-up of a merged run with `--follow-up <run-id>`: it reuses that run's approved spec while the change stays small. |
| `/factory:approve <id> <code>` | Pass a human gate. Only you can type this. |
| `/factory:epic <description>` | Split a big feature; `/factory:epic <epic-id>` dispatches ready items. |
| `/factory:status` | What is running and what waits on you. |
| `/factory:dashboard` | The live board on http://127.0.0.1:8787 |

To change a plan, reply with what you want instead of approving. After the build, reply with changes to the code the same way; for PR comments, `/factory:run <run-id>` and ask it to address them.

From a terminal (`factory` is `<plugin folder>/bin/factory`): `factory new --title "..." --quick` or `--follow-up <run>` starts a run in those lanes, `factory doctor` checks the setup, `factory status` lists runs, `factory cancel <run> --reason "..."` stops one, `factory clean <run>` removes a finished run's worktree.

### Parallel factories

```
echo "Add throttling to RFQ auto-quotes ..." | factory new --title "rfq throttling" --launch
echo "Expose accrued interest on the blotter ..." | factory new --title "accrued interest" --ticket PRICE-88 --launch
claude agents          # attach to whichever needs input
```

`--launch` runs `claude --bg "/factory:run <id>"` inside the run's worktree; if that fails it prints the command to run yourself. Keep parallelism at what you can review: two or three is a sensible start.

## Jira

Set in `.claude/factory.json`:

```json
"tracker": {
  "provider": "jira",
  "required": true,
  "jira": {
    "base_url": "https://yourco.atlassian.net",
    "project": "PRICE",
    "issue_type": "Story",
    "epic_issue_type": "Epic",
    "labels": ["factory"],
    "api_version": "3",
    "transitions": { "started": "In Progress", "pr_open": "In Review", "merged": "Done" }
  }
}
```

Credentials come from the environment of the shell that starts Claude Code, never from a file: `JIRA_EMAIL` and `JIRA_API_TOKEN` for Jira Cloud, or `JIRA_PAT` with `"api_version": "2"` for Data Center.

| When | What happens |
|---|---|
| Plan approved | A story is created with the spec's goal (a follow-up's request) and the acceptance criteria, or the ticket you named is linked and gets a comment. It moves to `started`. |
| Epic item starts | The epic gets one Jira epic, created once; each item's story is its child. |
| PR opened | PR title starts with the key; the ticket gets the PR link and moves to `pr_open`. |
| PR updated | A short comment with the new commit. |
| Merged | Comment, then `merged`. |

Transition names match either the transition or its target status, case-insensitively. With `"required": true` a run waits until its ticket exists; with `false` a tracker outage is recorded and the run carries on. Comments and transitions after creation are always best effort and show up in the run's activity. For another tracker use `"provider": "command"` with your own scripts (see `lib/tracker.py`).

## The board

`/factory:dashboard`, or `factory dashboard --repo /path/a --repo /path/b` for several repositories.

The line across the top is the factory: one station per stage, each run a small piece riding the belt. Circles are agents, diamonds are your decisions. The belt moves only while something is working; a station glows amber when a run there needs you and red when one is stuck. When a run advances, its piece glides to the next station.

| View | For |
|---|---|
| **Floor** (`1`) | Columns under each station. Cards show the gate track, what the agent is doing right now, diff size, rework count, agent tokens and agent time spent so far, ticket and a one-click copy of the approval command. |
| **Runs** (`2`) | One row per run with a ribbon of the time spent in each stage, amber for time waiting on people, and a Spent column with agent tokens, agent time and elapsed time. Sort by attention, age, time in step, size or tokens spent. |
| **Inbox** (`3`) | Only the decisions: questions with the recommended option, plan acceptance criteria, findings, and the command to copy. |

Also: `/` or `⌘K` to find any run, ticket or action; `n` for the next thing that needs you; `a` for activity across all factories; `?` for shortcuts. A run's drawer has its gates, acceptance criteria with the reviewer's evidence, findings, activity and every document. Its Spend tab breaks agent time and tokens down by stage and agent, with cache reads and writes shown apart. Only the factory's subagents are counted: the session running `/factory:run` is not, and figures appear when an agent finishes. The tab title and icon change when something needs you, and desktop notifications are one click away. Links like `#view=inbox&open=card:0:<run-id>` reopen a view.

- **Read-only on purpose.** There is no approve button: anything the page could click, a process on your machine could call.
- **Derived from the same records as the gates**, so it cannot show an approval the state machine does not recognise.
- **Live** over server-sent events. Activity lines hold a file name, a tool description or a program name, never full commands.
- **Nothing is fetched from outside.** Preact and htm, and IBM Plex Sans, are vendored in `lib/web/vendor` with their licences. No npm or build step.

To watch it move without spending tokens: `python3 tests/demo.py`, then open http://127.0.0.1:8790. `python3 tests/demo.py --record board.html` writes the same story as one self-contained page.

## Lanes and routing

Every run is in one of two lanes, recorded in the run and shown on the board. Code, not the model, decides when a run changes course: each check reads `git diff base..HEAD` and `.claude/factory.json`.

- **Full lane**, the default: discovery, spec, plan review and your plan approval, then the build.
- **Quick lane**, for a small change you can describe exactly: `factory new --quick`, or ask `/factory:run` for the quick lane. The request needs a description and an `## Acceptance criteria` heading with 1 to 15 bullets, or `factory new` refuses it. The request is the spec and its bullets are the acceptance criteria, so there are no plan gates: the run starts at the ticket or the build.

**Quick-lane limits.** A quick run stays quick only while its diff is within `routing.quick_lane`: at most `max_changed_lines` changed lines (60), no changed `risk_paths`, and no added lines in `dependency_files`. It must also not call for the security or jvm reviewer. The check runs on every new commit, whenever `factory next`, `verify`, `review` or `pr` is called. A quick run that breaks a limit moves to the full lane and keeps its commits: it gets discovery, a spec, plan review and your approval, and the builder carries on from those commits. Until then `verify`, `review` and `pr` refuse the run and point to `factory next`. `factory triage <run>` shows the check under `quick_lane`.

**Follow-ups.** `factory new --follow-up <run>`, or ask `/factory:run` to follow up a merged run. The parent must be merged, and its current spec approved and built. The follow-up copies that spec, plan, discovery and answers, and skips the plan gates on the strength of the parent's. Its acceptance criteria are the parent's plus the `## Acceptance criteria` bullets of the follow-up request, its ticket starts with the request, and its reviewers are told it is a follow-up. Plan feedback sends it to the planner at any time.

**Follow-up size limit.** A follow-up skips the plan gates only while its diff stays within the same `routing.quick_lane` limits. When a commit breaks one, the run is marked (`plan_required` in its `run.json`, and one `plan_required` event naming the reasons) and keeps its commits. It goes to the planner, who folds the request into the parent's spec, then to plan review and your plan approval, and then the builder carries on from the existing commits. The check runs on each new commit, and the mark is never undone: a later commit that shrinks the diff does not bring the skip back. Until the spec changes, `verify`, `review` and `pr` refuse the run, and resubmitting the parent's spec unchanged is refused. The lane stays `full`; security and jvm reviews come from ordinary triage, as in any full run.

**Security triage.** The code reviewer always runs. The security reviewer runs when a changed path matches `routing.security_review.path_globs` or an added line matches its `content_signals`; the jvm reviewer when `jvm_review` signals or the plan call for it. Otherwise the PR body says the review was skipped and why.

**The same in every lane.** No lane skips `factory verify`, a code review of the final commit, or the merge gate. `factory pr` is refused until the checks pass and every required reviewer approved that commit, and only you can approve the merge. With `pr.status_command` set, or `pr.provider` `github`, that approval is refused until the host reports the PR as merged.

## Epics

An epic is a dependency graph of ordinary runs, each with its own spec, reviews, ticket and PR.

1. `epic-planner` proposes items: contracts first, each safe to merge alone, with `depends_on` and `touches`. You approve the split.
2. An item is **ready** when its dependencies are **merged** and no active item touches the same paths. At most `epic.max_active` (3) are open at once, counting PRs awaiting review.
3. Each item is specced **only when dispatched**, against the main branch as it is then.
4. After merges, `/factory:epic <epic-id>` syncs and offers the next items.
5. The last item verifies the whole flow and removes scaffolding or flags.

## Configuration: `.claude/factory.json`

See `examples/factory.java.json`. The file is validated on every use and `factory doctor` explains any problem.

| Key | Meaning |
|---|---|
| `verify` | Commands that must exit 0. Put static analysis, ArchUnit, allocation tests or a JMH smoke check here. |
| `verify_timeout_seconds` | Hard limit per command, child processes included (default 1800). |
| `require_plan_approval` | Leave on until you trust the plan reviewer. |
| `max_plan_rounds`, `max_fix_rounds` | Rejections before the run asks you (3 each). |
| `max_agent_attempts` | Starts of one agent without any submission before the run asks you (3). |
| `jvm_review.path_globs` | Latency-critical modules. Concurrency, stream, off-heap and `BigDecimal` signals in added lines, or `needs_jvm_review` in the plan, also trigger it. |
| `routing.quick_lane.max_changed_lines` | Most lines (added plus removed, from `git diff base..HEAD`) a change may have and still be small enough for the quick lane (60). Exactly the limit is allowed; binary files count 0. A quick run over it moves to the full lane, and a follow-up over it goes through the plan gates (see [Lanes and routing](#lanes-and-routing)). `factory triage` reports the check under `quick_lane`. |
| `routing.quick_lane.risk_paths` | Paths that keep a change out of the quick lane, such as CI, hooks, the factory config, auth and migrations. A pattern matches an exact path, a directory when it ends in `/`, or a glob over the full path where `*` crosses `/`. A file renamed out of a risk path still counts. Changing one moves a quick run to the full lane and sends a follow-up through the plan gates. |
| `routing.quick_lane.dependency_files` | Build and lock files, such as `package.json`, `requirements*.txt`, `pom.xml` and `go.mod`. Any added line in one counts as a new dependency. A pattern matches the file name in any directory (`package.json` matches `web/package.json`) or the full path. A new dependency moves a quick run to the full lane and sends a follow-up through the plan gates. |
| `routing.security_review.path_globs` | Paths that call for the security reviewer, such as hooks, `.claude/`, CI and auth. A pattern matches an exact path, a directory when it ends in `/`, or a glob over the full path where `*` crosses `/`. A file renamed out of one of these paths still counts. The reason shows in `factory triage` under `security_reasons`. |
| `routing.security_review.content_signals` | Regular expressions (subprocess, file and network I/O, hooks, input parsing) that call for the security reviewer when any added line matches. Only added lines are scanned, so deleting risky code does not call for it. Each must compile. The defaults also cover common Python and Kotlin/JVM APIs, including dynamic code loading and web request handlers; a list you set replaces the defaults rather than extending them. With no matching path or added line, only the code reviewer runs, and the PR body says the security review was skipped. |
| `pr.provider` | `github` (uses `gh`), `command` (any host: your script gets `{branch} {base} {title} {body_file}` and prints the PR URL), `manual`, or `none` for a local trial. |
| `pr.status_command` | Asks your PR host whether the PR is merged, e.g. `["./scripts/pr-state.sh", "{branch}"]` (`{branch}` is the only placeholder). Used both by the approval at the final gate and by `factory sync`. It prints either gh's JSON, `{"state": "MERGED", "mergedAt": "2026-12-01T10:00:00Z"}` (the whole output or its last line), or a last line `STATE [TIMESTAMP]`, such as `MERGED 2026-12-01T10:00:00Z`. A bare `MERGED` or `OPEN` still works. Earlier lines are ignored. Timestamps need a zone (`Z` or `+05:30`) and are stored in UTC. Without a usable time, the time the factory saw the merge is stored and the `merged` event says so. With `pr.provider` `github` and no status command, the factory asks `gh pr view <branch> --json state,mergedAt`. **With a host**, the final approval is refused until it reports `MERGED`, and pr.json records the host's merge time. **Without one** (`none`, `manual`, or `command` with no status command), your approval is the record of the merge. If the host is slow to answer, approve with `factory approve` in a terminal or run `factory sync`, since `/factory:approve` has a 30s limit. |
| `tracker` | See [Jira](#jira). |

The main checkout's copy of this file wins over a worktree's, and no factory agent may write it.

## Models

Agents pin their model and effort, so a cheap orchestrator session does not make the planners and reviewers cheap: the analyst runs on Sonnet, everything else on Opus, all at high effort. Change the `model` and `effort` lines in `agents/*.md` to trade cost for quality; the builder and analyst are the cheapest to move to Sonnet.

## Limits, read before trusting it

- **Hooks are guard rails, not a security boundary.** They match command text and file paths. A determined process could get round them, and a build step executes repository code. Keep branch protection, required human approvals and CI on the server.
- `factory approve` refuses to run without a terminal, which stops agents' shells; it does not stop deliberate circumvention.
- The orchestrator session may write only to `.factory-work/` inside a run's worktree. Edit a run's code yourself in your editor, not in that session.
- Tested (`python3 tests/test_factory.py`): the state machine, every gate, every lane end to end through the CLI, disputes and stalls, the quality contracts, hook rules, token and time accounting, Jira against a fake server, epics, board data and the dashboard server. The board was driven in headless Chrome against the live demo, in both themes and at phone width. **Not tested: a full run with live agents**, a real Jira site, a real `gh` or Bitbucket PR, `--bg` launch, or Windows.
- On Windows, if `python3` is not on PATH, change `hooks/hooks.json`.
- If your organisation manages Claude Code, plugins, hooks or background sessions may be restricted. With sandboxing on, writes to `.git/factory` may need allowing.

## First trial

A throwaway repository with `"pr": {"provider": "none"}` and no tracker, one small feature, the board open. Then a real repository with one low-risk ticket and Jira on. Then two in parallel. Epics last.

## Layout

```
.claude-plugin/  plugin.json, marketplace.json
agents/          analyst planner plan-reviewer builder code-reviewer security-reviewer jvm-reviewer epic-planner
skills/          run approve epic status dashboard init
hooks/           hooks.json
lib/             factorylib.py (state machine) tracker.py (Jira) cli.py hooks.py board.py dashboard.py web/
bin/factory      CLI, on PATH inside Claude Code while the plugin is enabled
tests/           end-to-end tests with simulated agents and a fake Jira, and demo.py
CHANGELOG.md     what changed in each release
CHANGES.md       the 2.0 review write-up
```
