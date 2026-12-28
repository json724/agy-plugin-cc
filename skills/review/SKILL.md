---
name: review
description: Read-only code review of your changes by Antigravity (agy)
argument-hint: "[--base <ref>] [--background] [--model strong|fast|opus|sonnet|<id>] [--effort <level>] [--add-dir <dir>]... [focus]"
disable-model-invocation: true
allowed-tools:
  - Bash(python3 ${CLAUDE_PLUGIN_ROOT}/scripts/agy_companion.py *)
---

Run a read-only agy review. agy works in a disposable clone of the repo, so your files are never modified.

User input: $ARGUMENTS

Run with the Bash tool, timeout 600000 ms. Without focus text:
`python3 ${CLAUDE_PLUGIN_ROOT}/scripts/agy_companion.py review [flags]`
With focus text, pass it through a quoted heredoc, so the shell does not interpret it:
```bash
python3 ${CLAUDE_PLUGIN_ROOT}/scripts/agy_companion.py review [flags] - <<'AGY_FOCUS'
<focus>
AGY_FOCUS
```

Without `--base` it reviews uncommitted changes; with `--base main` it reviews the whole branch. If the job is still running when the wait ends, run `python3 ${CLAUDE_PLUGIN_ROOT}/scripts/agy_companion.py result <job> --wait 540`; do not start it again. Present agy's findings verbatim. If the output has a WARNING — EVIDENCE CHECK line, show it first: the listed names appear nowhere in the repo. Do not fix anything unless the user asks.
