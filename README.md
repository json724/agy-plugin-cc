# agy plugin for Claude Code

Delegate work from Claude Code to the [Antigravity CLI](https://antigravity.google) (`agy`) so it runs on your Antigravity quota instead of Claude tokens. Modeled on OpenAI's `codex-plugin-cc`.

## Skills

Every skill runs as a slash command. Claude can also start `rescue` on its own when you have told it to send that kind of work to agy, and use `status` and `result` to follow a job. The others set `disable-model-invocation: true`, so only you can start them.

| Skill | Who invokes it | What it does |
| --- | --- | --- |
| `/agy:rescue [flags] <task>` | You or Claude | Hands a bug, investigation or implementation to agy. |
| `/agy:review [--base <ref>] [focus]` | You | Read-only review of uncommitted changes, or of the branch against `<ref>`. |
| `/agy:adversarial-review [--base <ref>] [focus]` | You | Read-only critique of design, assumptions and tradeoffs. |
| `/agy:status [job]` | You or Claude | Lists jobs for this repo. |
| `/agy:result [job] [--wait <s>] [--full]` | You or Claude | Prints the output of the latest (or given) job, waiting for it if asked. |
| `/agy:cancel [job]` | You | Stops the running (or given) job. |
| `/agy:setup` | You | Checks version, sign-in and sandbox, and shows models and quota left. |

The `agy-rescue` subagent does the same as `rescue` from its own context.

### Where agy works

| Mode | agy works in | Your repo |
| --- | --- | --- |
| `--read-only`, and every review | a disposable clone | never changes |
| `--as-diff` (alias `--isolated`) | a disposable clone, where it edits and runs the tests | gets the exact changes when the job succeeds |
| neither | your working tree | is edited directly |

### Flags

- `--model <alias or id>`: `strong` (largest Gemini), `orchestrator` (a large model plans, a fast one executes), `fast`, `opus`, `sonnet`. Aliases are matched against `agy models`, because ids change every few weeks. Without it agy uses its own default; `AGY_COMPANION_MODEL` changes that.
- `--effort low|medium|high|xhigh|max`. With an alias, `xhigh` and `max` use the highest level that model has. Without the flag, `fast` uses `medium` and the other aliases `high`. It does not apply to `orchestrator`.
- `--add-dir <dir>`: a directory outside the repo that agy may read. Repeatable.
- `--allow-url <domain>`: a site agy may fetch in this job. Repeatable. Web search works without it.
- `--background`, `--wait <seconds>` (foreground limit, default 540).
- `--resume` (rescue only): continue the last agy task conversation in this repo.

## Install

```bash
claude plugin marketplace add json724/agy-plugin-cc
claude plugin install agy@agy-plugin-cc
```

Or from inside Claude Code: `/plugin marketplace add json724/agy-plugin-cc`, then `/plugin install agy@agy-plugin-cc`.

Requires `agy` 1.6 or later on PATH, signed in, `git`, and `python3` (standard library only).

### Updates

The plugin pins an explicit `version`, so you only receive a release when that version changes. Auto-update is off by default for third-party marketplaces. Either turn it on in `/plugin` → **Marketplaces** → `agy-plugin-cc` → **Enable auto-update**, or update by hand:

```bash
claude plugin update agy@agy-plugin-cc
```

Each release is tagged `agy--v<version>`.

## How it behaves, and why

Observed on agy 1.6.4 (Linux, WSL2, personal account) while building version 0.7. agy changed a lot between 1.3 and 1.6, and this version of the plugin needs 1.6 or later.

- **Headless agy edits other repositories if you let it.** Without `--mode`, `agy -p` runs in `auto` mode, which approves edits in any git repository on the machine. In a test, a job running in a disposable copy edited the original repo and an unrelated one. The plugin always starts agy with `--mode accept-edits --sandbox` and per-session rules that keep writes inside the workspace.
- **Your permission rules still apply.** `agy --settings` replaces the `permissions` of your `settings.json` instead of adding to them, so the plugin copies your rules into each session and adds its own: no writes outside the workspace, no `git push`, no `git commit`, no reading `.env` files. In a disposable clone your `write_file(...)` and `command(...)` allowances are left out, because an allowed command may run outside the sandbox. Your settings file is never edited.
- **agy can search and run tests.** Shell commands run in agy's sandbox: no network (except `--allow-url` domains) and writes only in the workspace, temp directories and build caches such as `~/.cache`. When agy works directly in your repo, a command you allow-listed in agy's settings (say `command(npm ci)`) can also run outside the sandbox. Headless agy still has no search or listing tool, so it uses `git grep` and `git ls-files`.
- **A denied action no longer costs you the job.** agy ends its turn with an empty answer when it needs a permission nobody can grant. The plugin tells it, in the same session, to go on without that action. What was denied is listed in the result.
- **Changes are computed by git, not written by the model.** After an `--as-diff` job the plugin compares the clone with its starting state and applies the difference file by file. If you changed a file meanwhile and its hunks no longer fit, that file is reported and left untouched. If the job fails, nothing is applied and the unfinished changes are saved as a patch.
- **The clone is standalone.** It has your uncommitted and untracked files, no remote, and no files shared with the original. Git-ignored `node_modules`, `.venv` and `venv` are linked in read-only so tests can run. Tools that write there need another cache path: Vitest, for example, needed `XDG_DATA_HOME=/tmp/... --no-cache`. A Python project installed in editable mode may import the original code, so agy is told to run `.venv/bin/python -m pytest`.
- **Gemini and Claude models have separate quotas.** Every result shows what was left when the job started. If a job runs out in the middle and you did not choose the model, it continues on the other group. The Claude quota is small: on the author's plan, one review of a 1,200-line diff with `opus` used about 30% of the weekly limit, and one of similar size with `strong` about 1% of the Gemini one.
- **Output is short, because Claude pays to read it.** Reports over 12,000 characters are cut and saved to a file (`AGY_COMPANION_MAX_REPORT` changes the limit). `/agy:result --full` prints everything.

Job records, logs, reports and patches live in `$CLAUDE_PLUGIN_DATA` (falls back to `~/.claude/agy-companion`). To open a job's conversation yourself, run `agy --conversation <id>` with the id that `/agy:result --full` prints.

`agy --hub`, the browser UI added in agy 1.6, cannot be combined with headless mode, so the plugin does not use it.

## Evidence checks

agy sometimes fills gaps with names that sound right but are not in the code: dict keys, parameter names, schema constraints. The plugin defends against that in two layers:

1. **Evidence rules in the prompt.** agy must cite `path:line`, copy identifiers character-for-character, and mark anything it did not confirm as "(inferred)".
2. **A mechanical check on the answer.** Every backticked identifier containing `_` or `.` is searched, as a whole word:
   - `WARNING — EVIDENCE CHECK`: the name appears nowhere in the repo. Treat it as invented until you check it.
   - `Evidence note`: the name exists in the repo but not in the files cited. The citation next to it may be wrong.

The check proves a name exists; it does not prove the name sits under the right parent key, or that a claimed precondition is true. For contracts you will code against, re-read the cited lines.

## Risks and limits

- **It depends on agy's behavior, which changes often.** If a later agy changes the JSON output or the permission rules, the first symptom is jobs ending as `failed`. Run `/agy:setup` to check.
- **The sandbox is agy's.** The plugin configures it but does not enforce it. If it is not available on your machine, `/agy:setup` says so, and agy can only read and edit files by path.
- **Without `--as-diff`, agy edits your working tree directly and without asking.** Commit or stash first.
- **A read-only job can still send your code to Google.** That is how agy works. `.env` files are kept out; other secrets committed to the repo are not.
- **Output quality is agy's, not Claude's.** Claude relays the report; beyond the evidence check, it does not re-verify it unless you ask.

## Development

```bash
python3 -m unittest discover tests   # uses a fake agy; spends no quota
```

## Not included (yet)

- The review gate from `codex-plugin-cc` (a Stop hook that makes the external agent review every Claude turn). It would spend agy quota on every turn, so it is left out until there is a clear need.

## License

MIT. See [LICENSE](LICENSE).
