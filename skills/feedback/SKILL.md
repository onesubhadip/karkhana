---
name: feedback
description: Human feedback on a factory run's plan or code, from any session. Typed by the user only.
argument-hint: "<run-id> <plan|code> <what you want changed>"
disable-model-invocation: true
---

The user typed feedback: $ARGUMENTS

A hook records it before you see this, in the user's own words, and blocks the prompt if the run is unknown or there is nothing to give feedback on yet (for example `code` before the first build). Never record it again yourself.

Confirm with `factory show <run-id> feedback` that it was recorded, and with `factory next <run-id>` where the run goes next (`plan` feedback sends it back to the planner; `code` feedback sends it to the builder). Then tell the user in one or two lines:
- if the run belongs to an epic with the autopilot on (`factory epic show <epic>` has `"autopilot": true`), the autopilot resumes it within a minute and nothing else is needed;
- otherwise, resume it with `/factory:run <run-id>` in this session or in the run's own session.

Do not start the run's loop in this session unless the user asks.
