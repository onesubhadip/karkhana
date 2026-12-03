# Changelog

Notable changes to the factory plugin, newest first. The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and the version is in `.claude-plugin/plugin.json`. `CHANGES.md` is the review write-up of 2.0, not a changelog.

## [2.3.0] - 2026-12-03

Faster and more autonomous epics in large monorepos, and human gates that are easier to act on from the board.

### Added
- Plan review from the board: at every human gate `factory next` returns `review_url` (a deep link to a full-width plan review page) and `spec_path`, and the run skill prints both above the approval command, with `factory dashboard --detach` when the board is not running. The page shows the goal, lane, ticket, touched paths, acceptance criteria, the plan reviewer's verdict and findings, the discovery questions and answers, a diff against the previous spec version, and the approval command. `GET /api/review` serves its data; `factory show <run> spec --html` writes it as one self-contained HTML file.
- Mermaid diagrams: the planner may add ```` ```mermaid ```` blocks under `## Diagrams`; the plan review page draws them with a vendored Mermaid, loaded lazily with `securityLevel: "strict"`, falling back to the source.
- `/factory:feedback <run> <plan|code> <text>`: push back from any session, recorded by a hook like approvals.
- Model tags: an agent shows its declared model and effort from its frontmatter when it starts, then the actual model from its transcript. `usage.jsonl` records the model, and Spend breaks tokens down by model.
- Board: an `Epics` focus switcher replaces the header chips (search, pins, progress, needs-you badges; `#epic=` deep links), and epic lanes collapse to a one-line summary that still shows when a lane needs you.
- Autopilot: `factory autopilot [--epic E] [--detach | --once | --status | --stop]`, one per repository. Each tick it syncs merges, dispatches and launches ready items of epics with the autopilot on (`factory epic autopilot <epic> on|off`), resumes runs that can continue but have no live session, and predicts conflicts. It never approves, merges or answers; a run it resumed 3 times without progress goes to the `stalled` gate. The board shows its last tick. `/factory:epic` offers it after the epic plan is approved, and `/factory:approve` leaves autopilot runs to it.
- Conflict prediction: `git merge-tree` between active branches (`factory conflicts`, `factory epic show`, every autopilot tick), shown on both cards.
- `factory refresh <run>`: when `origin/<base>` moves and the branch conflicts or is more than `refresh.max_behind_commits` behind, `factory next` asks for it. A clean merge with an unchanged `git patch-id` carries review verdicts over and re-runs only verify; otherwise verify and reviews run again, and conflicts go to the builder.
- Selective verify: `verify` entries may be `{"cmd", "paths"}` and run only when the diff touches their paths, with `{changed_files}` and `{changed_dirs}` placeholders. An epic's last item, risk paths, and a diff no command matches run everything.
- `verify_concurrency` limits parallel verifies with slot locks; waiting runs show "queued for verify".
- Epic items may be `"lane": "quick"`.

### Changed
- Epic items are held only over `epic.exclusive_paths`, not over overlapping `touches`. Set `epic.hold_on_overlap: true` for the old behaviour. The epic planner describes `touches` as a scope hint and names shared hot spots.
- A run's diff is measured from its merge base with `base_sha`, which a refresh moves to the base it merged.
- `factory doctor` warns when git is older than 2.38, and shows path-filtered verify commands.

## [2.2.0] - 2026-12-03

### Added
- Smart routing:
  - Routing config: `routing.quick_lane` and `routing.security_review` in `.claude/factory.json`, validated on every use, a lane on every run, and `factory triage` reporting the quick-lane check (#6).
  - Security triage: the security reviewer runs only when a changed path or an added line calls for it, and the PR body says when it was skipped and why (#7). The default content signals cover Python and Kotlin/JVM process, file, network and parsing APIs (#8).
  - Quick lane: `factory new --quick` for a small change with a description and acceptance criteria. No spec or plan gates; a diff that breaks a `routing.quick_lane` limit moves the run to the full lane and keeps its commits (#9).
  - Follow-up runs: `factory new --follow-up <run>` reuses a merged run's approved spec and skips the plan gates (#10).
  - The board shows each run's lane and follow-up parent (#11).
- A follow-up whose diff breaks a `routing.quick_lane` limit goes through the planner, plan review and your plan approval, keeping its commits. It is marked `plan_required` once and the mark is never undone; `factory verify`, `review` and `pr` refuse it until the spec folds in the request. The board shows the gates as pending and says why in the feed.
- End-to-end tests drive the quick, rerouted, follow-up, oversized follow-up and full lanes, and the merge gate, through the CLI.

### Changed
- `--quick` and `--follow-up` are public and listed in `factory new --help`.
- A follow-up run's ticket starts with the follow-up request, not the parent spec's goal.
- The planner, plan-review and review steps of a follow-up carry `follow_up`. The code reviewer reads the follow-up request, and files it needs are not scope findings just because they are in `outside_plan`.
- README.md documents lanes and routing, and the run skill passes `--quick` or `--follow-up` only when you ask for them.

### Fixed
- The merge gate asks the PR host before recording a merge, and records the host's merge time (#3).
- `factory new --base origin/<branch>` is normalised to the branch name; a base on another remote is refused (#4).
- Spend (#5): spend ends at the merge time, an unfinished agent ends at its last activity, oversized token records are skipped, and agent time is omitted when no agent ran.

### Rejected alternative
- A release section in `CHANGES.md`. That file is a 2.0 review write-up, not a changelog, and mixing the two makes both harder to read.
