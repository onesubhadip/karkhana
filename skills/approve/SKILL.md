---
name: approve
description: Human approval for a factory gate. Typed by the user only.
argument-hint: "<run-id | epic-id> <code>"
disable-model-invocation: true
---

The user typed an approval: $ARGUMENTS

A hook records it before you see this, and blocks the prompt if the code is wrong or stale. Confirm with `factory next <id>` (or `factory epic show <id>`) that the gate has moved. If it has not, say the approval was not recorded and why; never try to record it yourself.

If recorded and the run belongs to an epic with the autopilot on (`factory next <id>` is not a human step and `factory epic show <epic>` has `"autopilot": true`): do not take the run over in this session. Say "Approved. The autopilot resumes it within a minute." and stop. The same goes for an epic plan approval of an epic whose autopilot is on.

Otherwise, if recorded: for a run, continue its loop (enter its worktree first with EnterWorktree `path`). If the `/factory:run` instructions are not already in this session, read `${CLAUDE_PLUGIN_ROOT}/skills/run/SKILL.md` and follow them with that run id. For an epic, follow the dispatch section of `${CLAUDE_PLUGIN_ROOT}/skills/epic/SKILL.md`.
