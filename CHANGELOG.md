# Changelog

Notable changes to the factory plugin, newest first. The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and the version is in `.claude-plugin/plugin.json`. `CHANGES.md` is the review write-up of 2.0, not a changelog.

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
