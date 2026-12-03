---
name: init
description: Set up the software factory in the current repository, including verification, pull requests and the Jira tracker.
disable-model-invocation: true
---

1. Run `factory init`.
2. Read the generated `.claude/factory.json`, the repository's build files and its CI configuration. Propose:
   - `verify`: the commands CI really runs (build, tests, static analysis). They must exit 0 on a clean main branch.
   - `jvm_review.path_globs`: latency-critical modules, if it is a JVM project.
   - `pr`: `github` if `origin` is on GitHub, `command` with the user's script for another host, or `manual`.
   - `tracker`: ask whether the team uses Jira. If so, ask for the site URL, the project key, the issue type for stories and epics, and the names of their workflow statuses for "started", "in review" and "done". Set `tracker.provider` to `jira` and fill `tracker.jira`. Tell the user to export `JIRA_EMAIL` and `JIRA_API_TOKEN` (Jira Cloud; token from id.atlassian.com) or `JIRA_PAT` (Data Center) in the shell that starts Claude Code. Never write a token into any file.
3. Apply what the user agrees to. Run `factory doctor` and fix what it reports, or explain to the user what they need to do.
4. Suggest merging the permission rules in `${CLAUDE_PLUGIN_ROOT}/examples/settings.json` into committed or user settings so background runs are not stopped by prompts; the user adds them.
