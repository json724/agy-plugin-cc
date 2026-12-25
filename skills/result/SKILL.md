---
name: result
description: Show the output of the latest (or a given) agy (Antigravity) job. Use when an agy job started in the background has finished.
argument-hint: "[job-id] [--wait <seconds>] [--full]"
allowed-tools:
  - Bash(python3 ${CLAUDE_PLUGIN_ROOT}/scripts/agy_companion.py *)
---

Run with the Bash tool, timeout 600000 ms: `python3 ${CLAUDE_PLUGIN_ROOT}/scripts/agy_companion.py result $ARGUMENTS`

`--wait 540` waits for a job that is still running; `--full` adds the whole report (long ones are cut) and the list of files agy read. Show the output to the user as-is.
