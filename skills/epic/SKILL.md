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
3. Show the items as a table (key, title, depends on, touches), the contracts and open questions. Print the approval command and stop. If the user wants changes, start the planner again with their words.

## Dispatch (approved epic, or when resuming)
1. `factory sync` to pick up merged pull requests.
2. `factory epic show <epic>`.
3. If items are `ready`, list them and ask whether to start them. On yes: `factory epic dispatch <epic> --launch`. If launching fails, pass on the printed commands.
4. Report: merged, PR open (needs the user's review), active, waiting and what on, and any run that needs the user, with its command. When Jira is configured, the epic and each item get tickets automatically as items start.
5. If everything is merged, say the epic is complete.

If a merged item changed the assumptions behind items not yet started, tell the user and offer to have the epic-planner revise those items. A revised plan needs approval again.
