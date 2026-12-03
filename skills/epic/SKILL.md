---
name: epic
description: Break an epic into several factory runs with dependencies, one pull request each, and keep dispatching them.
argument-hint: "<epic description | epic-id>"
disable-model-invocation: true
---

You coordinate an epic. You never build anything in this session.

Input: $ARGUMENTS

## New epic
1. Save the user's description verbatim to `.factory-work/epic-intake.md`; `factory epic new --title "<short>" --intake <file>`.
2. Start the `factory:epic-planner` subagent with the epic id.
3. Show the items as a table (key, title, lane, depends on, touches), the contracts and open questions. Print the approval command and stop. If the user wants changes, start the planner again with their words.

## Autopilot (once, right after the epic plan is approved)
If `factory epic show <epic>` has `"autopilot": false` and the user has not been asked for this epic yet, ask with AskUserQuestion: "Start autopilot for this epic?" Options: "Yes (Recommended)": the factory starts ready items, up to `epic.max_active`, and resumes runs on its own after you approve or give feedback from any session; it never approves, merges or answers questions. "No": you dispatch items with `/factory:epic <epic>`.
- On yes: `factory epic autopilot <epic> on`, then `factory autopilot --detach`. Say that the board shows the autopilot's last tick, that approvals and `/factory:feedback` work from any session, and that `factory epic autopilot <epic> off` turns it off. Then report as in step 4 below and stop: do not dispatch in this session.
- On no: `factory epic autopilot <epic> off` and continue with Dispatch.

## Dispatch (approved epic, or when resuming)
1. `factory sync` to pick up merged pull requests.
2. `factory epic show <epic>`. If `autopilot` is true, the autopilot dispatches and resumes runs: skip step 3, and check `factory autopilot --status`; if it is not running, offer `factory autopilot --detach`.
3. If items are `ready`, list them and ask whether to start them. On yes: `factory epic dispatch <epic> --launch`. If launching fails, pass on the printed commands.
4. Report: merged, PR open (needs the user's review), active, waiting and what on (a `held` item names the exclusive paths in `held_on`), predicted `conflicts` between active runs, and any run that needs the user, with its command. When Jira is configured, the epic and each item get tickets automatically as items start.
5. If everything is merged, say the epic is complete.

If a merged item changed the assumptions behind items not yet started, tell the user and offer to have the epic-planner revise those items. A revised plan needs approval again.
