---
name: setup
description: Check that the agy CLI is installed and signed in
disable-model-invocation: true
allowed-tools:
  - Bash(python3 ${CLAUDE_PLUGIN_ROOT}/scripts/agy_companion.py *)
  - Bash(agy models *)
---

Run with the Bash tool, timeout 240000 ms: `python3 ${CLAUDE_PLUGIN_ROOT}/scripts/agy_companion.py setup`

Show the result: version, sign-in, sandbox, the model each alias points to, and the quota left. If sign-in failed, tell the user to run `! agy` once to sign in interactively; if the version is too old, to run `! agy update`. `agy models` lists every model id; AGY_COMPANION_MODEL sets the default.
