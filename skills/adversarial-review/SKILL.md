---
name: adversarial-review
description: Have Antigravity (agy) challenge the design, assumptions and tradeoffs of your changes
argument-hint: "[--base <ref>] [--background] [--model strong|fast|opus|sonnet|<id>] [--effort <level>] [--add-dir <dir>]... [focus]"
disable-model-invocation: true
allowed-tools:
  - Bash(python3 ${CLAUDE_PLUGIN_ROOT}/scripts/agy_companion.py *)
---

Run a read-only adversarial review with agy. It works in a disposable clone of the repo, so your files are never modified.

User input: $ARGUMENTS

Run with the Bash tool, timeout 600000 ms. Without focus text:
`python3 ${CLAUDE_PLUGIN_ROOT}/scripts/agy_companion.py adversarial-review [flags]`
With focus text, pass it through a quoted heredoc, so the shell does not interpret it:
```bash
python3 ${CLAUDE_PLUGIN_ROOT}/scripts/agy_companion.py adversarial-review [flags] - <<'AGY_FOCUS'
<focus>
AGY_FOCUS
```

Present agy's critique verbatim (with any WARNING — EVIDENCE CHECK line first), then add one line with your own take on whether its strongest point holds, citing path:line. Do not change code unless the user asks.
