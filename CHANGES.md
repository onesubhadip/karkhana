# 2.0: review findings and what changed

The 1.x core was sound: stages derived from evidence, approvals bound to a spec hash, reviews bound to a commit, verification as an exit code. 2.0 keeps that core and fixes what was around it.

## Blocking

| Finding | Change |
|---|---|
| No `.claude-plugin/plugin.json` or `marketplace.json`, so the documented install could not work. | Added both; `claude plugin validate .` passes. |
| Jira was not implemented. | `lib/tracker.py`: Jira Cloud (v3, rich text) and Data Center (v2), or your own scripts. Ticket created or linked after plan approval, PR linked, status moved on PR and merge, epics get one Jira epic with child stories. Credentials only from the environment. |

## Gate holes

| Finding | Change |
|---|---|
| The builder could edit the main checkout's `.claude/factory.json` by absolute path, the file meant to stop it relaxing its own gates. | Hooks deny writes to either copy from any factory agent, including through `sed -i`, `>`, `mv` and the like. |
| The builder could write anywhere on disk. | Writes are limited to its worktree (and the temp directory, outside the repository). |
| Nothing stopped the orchestrator from writing code itself instead of delegating. | Inside a run's worktree, the orchestrator may write only `.factory-work/`. |
| `git commit --amend` or a rebase after the PR opened made `factory pr` fail (no force push). | Hooks deny amend, rebase and filter-branch for the builder; the prompt explains why. |
| Any agent could run `factory approve` by a route the text guard missed. | The CLI refuses approval without a terminal; agent shells never have one. Settings example also denies it. |

## Loops left to the model's judgement

| Finding | Change |
|---|---|
| A builder that disagreed with findings and made no commit sent the run round the same step forever. | New `disputed` gate: you see the findings and the builder's reasoning, approve to accept it (or re-run flaky checks), or give feedback. The PR shows the override. |
| An agent that crashed or never submitted was retried indefinitely. | New `stalled` gate after `max_agent_attempts` (3) starts without progress. |
| Human feedback on code was possible only after a PR existed. | `factory feedback <run> code` works from the first build. |

## Quality floor, enforced by the CLI

| Finding | Change |
|---|---|
| Acceptance criteria were checked only if the reviewer felt like it. | The code reviewer must submit one `met / unmet / untested` entry with evidence per criterion; it cannot approve unless all are met. The PR body shows them as a checklist. |
| A spec could be one line. | Specs must have Goal, Non-goals, Design, Tasks and Test plan headings; at most 15 criteria. |
| Blockers could be vague. | A blocker or major without a concrete failure scenario is refused. |
| Build reports could omit testing. | A `Tests run` section is required. |
| Discovery questions were plain strings. | Questions carry options, a recommendation and a reason; the orchestrator asks them with AskUserQuestion. Old string questions still work. |
| The orchestrator wrote each subagent's prompt itself. | `factory next` returns the exact `prompt`; the orchestrator passes it verbatim. |

## Robustness

| Finding | Change |
|---|---|
| A process killed while holding a lock blocked every factory until someone deleted the file. | Locks record their holder; a dead holder's lock is broken. Locks are re-entrant. |
| `git fetch` ran while holding the global create lock. | Fetch happens first, outside the lock. |
| A hanging test hung the factory. | `verify_timeout_seconds` (1800) kills the command and its children. |
| Most artifact writes skipped the run lock. | Every mutation runs under it. |
| Ordering of evidence used one-second timestamps. | Evidence records a precise time; disputes compare that. |
| Each PR update posted the full body as a new GitHub comment. | The PR description is edited in place, plus one short comment naming the new commit. |
| Bad configuration failed somewhere deep. | Configuration is validated on every use, with messages that say what to fix. `factory doctor` checks config, base branch, `gh`, the PR script, Jira credentials (with a live call) and stale locks. |
| Finished worktrees had to be removed by hand. | `factory clean <run>` for merged or cancelled runs. |

## Agents

- Every agent pins `model` and `effort`, so a cheap orchestrator session no longer makes the analyst, builder and code reviewer cheap (they were `inherit`).
- Prompts rewritten: explicit procedures, what to check in what order, how to handle a dispute, never weaken checks, never rewrite history, and what the CLI will refuse and why.
- The epic planner's handoff text no longer refers to a worktree it does not have.

## Board

Rebuilt around a production line instead of a generic kanban: stations along a belt that moves only while agents work, runs as pieces that glide between stations. Floor, Runs (with a time-in-stage ribbon showing time waiting on people) and Inbox views; command palette; keyboard shortcuts; copy-the-command on cards; acceptance criteria with evidence; ticket and diff-size on every card; desktop notifications; a favicon that shows when something needs you; deep links. Still read-only, still no network and no build step.

## Tests

18 to 41 end-to-end tests: contracts, disputes, stalls, Jira against a fake server (create, link, epics, failures, missing credentials), guard holes, stale locks, timeouts, terminal-only approval, config validation, clean-up, and the new board fields.
