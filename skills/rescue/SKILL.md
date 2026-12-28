---
name: rescue
description: Delegate a task (bug, investigation, implementation) to Antigravity (agy), spending Google's quota instead of Claude tokens. Use when the user asks to hand work to agy, Antigravity or Gemini, or has said this kind of task should go to agy.
argument-hint: "[--background] [--as-diff] [--read-only] [--resume] [--model strong|orchestrator|fast|opus|sonnet|<id>] [--effort low|medium|high|xhigh|max] [--add-dir <dir>]... [--allow-url <domain>]... <task>"
allowed-tools:
  - Bash(python3 ${CLAUDE_PLUGIN_ROOT}/scripts/agy_companion.py *)
  - Bash(git diff *)
  - Bash(git status *)
---

Delegate this task to the Antigravity CLI through the companion script.

User input: $ARGUMENTS

1. Split the input into flags and task text. If the task text is vague, rewrite it into a self-contained instruction for an agent that has not seen this conversation: name the files, the expected behavior, the constraints you already know, and the command that verifies it. Do not add new scope.
2. Pick the mode unless the user did:
   - `--read-only` to investigate or explain. agy works in a disposable clone.
   - `--as-diff` to change code. agy edits and runs the tests in a disposable clone, and its exact changes are applied to the repo at the end. You can keep working meanwhile.
   - Neither: agy edits the working tree directly. For folders without git, or when the user asks for it.
3. Run with the Bash tool, flags first and the task via a single-quoted heredoc (so apostrophes, quotes, `$vars`, backticks and newlines never break quoting). Use `run_in_background: true` if you have other work to do; otherwise use timeout 600000 ms:
   ```bash
   python3 ${CLAUDE_PLUGIN_ROOT}/scripts/agy_companion.py task [flags] <<'AGY_TASK'
   <task>
   AGY_TASK
   ```
   If it says the job is still running, run `... result <job> --wait 540`. Never start it again.
4. The output is short on purpose: status, quota left, denials, evidence check, files changed, report. Tell the user the outcome, starting with any ERROR or WARNING. Names in a WARNING — EVIDENCE CHECK line appear nowhere in the repo: never present them as fact.
5. Do not re-implement or deeply re-review agy's work unless the user asks; the point is to save Claude tokens. Check the claims your next step depends on. If a file is reported as NOT APPLIED, show its hunk to the user before applying it by hand.
6. Never call `agy` directly and never add `--dangerously-skip-permissions`. If agy was denied something the task needs, show the suggested fix and let the user decide.

Models: without `--model`, agy uses its own default (a Gemini model). `orchestrator` plans with a large model and executes with a fast one; `strong` is the largest Gemini; `fast` is for simple or bulk work. `opus` and `sonnet` run Claude on a separate and much smaller quota, so keep them for work where a second Claude opinion pays off.
