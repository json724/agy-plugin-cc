#!/usr/bin/env python3
"""Companion runtime for the agy Claude Code plugin.

Delegates work to the Antigravity CLI (`agy`) in headless mode and tracks each
delegation as a job, so long tasks can run in the background.

Facts about headless agy (observed on 1.6.4) this script is built around:
  * Without `--mode`, headless agy runs in `auto` mode: it edits files in ANY
    git repository on the machine, not only in its workspace. Every job is
    therefore started with `--mode accept-edits --sandbox` and session rules.
  * `--settings` applies to one session and is never saved, but its
    `permissions` object REPLACES the user's rules instead of adding to them.
    session_settings() merges both, so the user's deny rules keep working.
  * An explicit deny rule is a soft error: agy reads it and goes on. An action
    that would need a prompt ends the turn with an empty answer. The job then
    asks agy, in the same session, to continue without that action.
  * The sandbox does not mount what no rule mentions. A `read_file` allow rule
    mounts a path read-only, unless a deny rule covers one of its parents.
  * Inside the sandbox git cannot follow a linked worktree back to its main
    repository, so isolated jobs run in a standalone local clone.
  * Headless agy has no search or listing tool: it searches through the shell.
  * The prompt goes through stdin (`--input-format stream-json`), which has no
    argv size limit and keeps the session open for the follow-up above.
  * agy sometimes fills gaps with plausible-looking identifiers (dict keys,
    parameter names) that do not exist in the code. Every response is checked:
    backticked identifiers must appear, as whole words, in the files it cites.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from datetime import datetime
from pathlib import Path

MIN_AGY = (1, 6, 0)
DATA_DIR = Path(
    os.environ.get("CLAUDE_PLUGIN_DATA")
    or Path.home() / ".claude" / "agy-companion"
)
JOBS_DIR = DATA_DIR / "jobs"
# Snapshots live under $HOME rather than /tmp so they survive tmp cleaners
# while a long job is running.
SNAPSHOTS_DIR = Path(os.path.realpath(os.path.expanduser(
    os.environ.get("AGY_COMPANION_WORKTREES")
    or Path.home() / ".cache" / "agy-companion" / "worktrees"
)))
AGY_HOME = Path.home() / ".gemini" / "antigravity-cli"
AGY_SETTINGS = Path(os.environ.get("AGY_SETTINGS") or AGY_HOME / "settings.json")
CONTEXT_DIRNAME = ".agy-context"
DEFAULT_WAIT_SECONDS = 540  # stays under Claude Code's 10-minute Bash cap
MAX_JOB_SECONDS = int(os.environ.get("AGY_COMPANION_MAX_SECONDS") or 3600)
MAX_REPORT_CHARS = int(os.environ.get("AGY_COMPANION_MAX_REPORT") or 12000)
MAX_NUDGES = 3
TERMINAL = {"completed", "failed", "cancelled"}
# Installed dependencies are git-ignored, so a clone lacks them; they are linked
# in (read-only) so agy can run the tests.
DEPENDENCY_DIRS = ("node_modules", ".venv", "venv")
# Left behind by test runs; never part of a change, even if the repo does not ignore them.
GENERATED = ("__pycache__/", "*.pyc", ".pytest_cache/", ".mypy_cache/", ".ruff_cache/", ".coverage", "htmlcov/")
READ_TOOLS = {"read_file", "view_file"}
WRITE_TOOLS = {
    "edit_file", "write_file", "write_to_file", "sed_file",
    "replace_file_content", "multi_replace_file_content",
}

# Model ids change every few weeks, so aliases are matched against `agy models`.
# {effort} is filled with --effort, or the alias's default, or "high".
MODEL_ALIASES = {
    "orchestrator": (r"orchestrator-neon$", r"orchestrator"),
    "strong": (r"^gemini-.*neon-{effort}$", r"^gemini-.*carbon-{effort}$", r"^gemini-.*-{effort}$"),
    "fast": (r"^gemini-.*helium-{effort}$", r"^gemini-.*(hydrogen|flash)-{effort}$"),
    "opus": (r"^claude-opus-.*-{effort}$",),
    "sonnet": (r"^claude-sonnet-.*-{effort}$",),
}
DEFAULT_EFFORT = {"fast": "medium"}

TOOL_RULES = """\
- Search with the shell: `git grep -n <pattern>`, `git ls-files`, `git log`. Do not guess file names. Chain short read-only commands with `&&` or `;`, and make independent calls in parallel.
- Commands run in a sandbox: no network, and writes only inside the workspace.
- Run the tests, linters or type checks that cover your work whenever they exist.
- If a tool call is denied, do not retry it or work around it. Continue without it and say so in the report.
- Do not commit, push, or change git configuration."""

READ_ONLY_RULES = f"""\
Operating rules for this session:
- You are in a disposable copy of the repository, and this task is READ-ONLY: report, do not change the code.
{TOOL_RULES}"""

ISOLATED_RULES = f"""\
Operating rules for this session:
- You are in a disposable copy of the repository. Edit the files here directly: your changes are collected with git and applied to the user's repository when you finish. Do not paste diffs in the answer.
{TOOL_RULES}"""

WRITE_RULES = f"""\
Operating rules for this session:
- You are working directly in the user's repository. Edit files as needed to complete the task, and nothing beyond it.
{TOOL_RULES}"""

WRITE_REPORT = """\
Finish with a short report: what you changed (path:line), what you ran to verify it and the outcome, and what remains unverified. Under 200 words; do not repeat the code you wrote."""

READ_REPORT = """\
Report in plain Markdown, conclusion first, citing code as path:line. Be brief: no preamble, no restating of the task, no long code quotes. Length should follow the request; when it sets none, stay under 500 words."""

EVIDENCE_RULES = """\
Evidence rules (your answer is machine-checked against the code; follow them silently, without a section about them):
- Every concrete claim about code (a name, dict key, parameter, type, default, constraint, return shape) must come from lines you opened in this session. Cite them as path:line and copy identifiers character-for-character, in backticks.
- Docstrings, comments and names are not the code. Where they disagree with it, report what the code does.
- When you state a constraint, say whether the signature or schema enforces it or a check at runtime does.
- If you cannot confirm a claim, mark it "(inferred)". Never fill a gap with a name that merely sounds right.
- Answer what was asked and nothing else. Fewer verified items beat a complete-looking answer with guesses."""

WRITE_EVIDENCE = """\
Evidence: name only identifiers you saw in lines you opened in this session, copied character-for-character, and cite path:line. Mark anything you did not confirm as "(inferred)"."""

NUDGE = """\
That action was denied, and it stays denied: do not retry it or look for another way to do it. Continue the task without it, then finish with the report you were asked for, and state in it what you could not do."""

QUOTA_RESUME = """\
The previous model ran out of quota in the middle of this task. Check what is already done, finish the rest, and end with the report you were asked for."""

REVIEW_PROMPT = """\
You are a senior code reviewer. Review the change described in {context_file}.

Start by reading {context_file}. Then read the surrounding code in the repository to judge the change in context, and run the tests that cover it when you can.

Focus on defects that matter: correctness bugs, broken edge cases, data loss, security issues, concurrency problems, and regressions against existing callers. Ignore pure style nits.

For every finding give: severity (critical/high/medium/low), path:line, what is wrong, a concrete failure scenario, and the suggested fix. Order findings by severity. If you find nothing significant, say so plainly and state what you checked.
{focus}
{rules}"""

ADVERSARIAL_PROMPT = """\
You are an adversarial design reviewer. Your job is to find the strongest reasons this change is the wrong approach, not to polish it.

Start by reading {context_file}, then read the surrounding code in the repository.

Challenge: the assumptions the change relies on, the chosen design versus simpler alternatives, failure modes under load, bad input, or partial failure, hidden coupling, and anything that will be expensive to undo later. For each point give the evidence (path:line), why it matters, and what you would do instead. End with a verdict: ship / ship with changes / rethink.
{focus}
{rules}"""


# --------------------------------------------------------------------------
# small helpers


def die(msg: str, code: int = 1) -> None:
    print(f"agy-companion: {msg}", file=sys.stderr)
    sys.exit(code)


def now() -> float:
    return time.time()


def fmt_ts(ts: float | None) -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(ts)) if ts else "-"


def git(*args: str, cwd: str | Path, check: bool = True, input: bytes | None = None) -> str:
    proc = subprocess.run(
        ["git", *args], cwd=cwd, capture_output=True, input=input, check=False
    )
    if check and proc.returncode != 0:
        raise RuntimeError(
            f"git {' '.join(args)} failed: {proc.stderr.decode(errors='replace').strip()}"
        )
    return proc.stdout.decode(errors="replace")


def git_diff(cwd: str | Path, *args: str, repo: tuple[str, ...] = ()) -> bytes:
    """A binary-safe diff that `git apply` can read, whatever the user's git config says."""
    return subprocess.run(
        ["git", *repo, "-c", "diff.noprefix=false", "-c", "diff.mnemonicPrefix=false", "diff", "--binary",
         "--full-index", "--no-renames", "--no-ext-diff", "--no-textconv", "--no-color", *args],
        cwd=cwd, capture_output=True, check=True,
    ).stdout


def repo_root(cwd: str) -> str | None:
    try:
        return git("rev-parse", "--show-toplevel", cwd=cwd).strip() or None
    except RuntimeError:
        return None


def workspace_key(path: str) -> str:
    return hashlib.sha1(path.encode()).hexdigest()[:12]


def require_agy() -> str:
    exe = shutil.which("agy")
    if not exe:
        die("the `agy` CLI is not on PATH. Install Antigravity CLI and sign in (run `agy` once interactively).")
    return exe


# --------------------------------------------------------------------------
# job store


def job_path(job_id: str) -> Path:
    return JOBS_DIR / f"{job_id}.json"


def save_job(job: dict) -> None:
    JOBS_DIR.mkdir(parents=True, exist_ok=True)
    tmp = job_path(job["id"]).with_suffix(".tmp")
    tmp.write_text(json.dumps(job, indent=2))
    tmp.replace(job_path(job["id"]))


def load_job(job_id: str) -> dict:
    p = job_path(job_id)
    if not p.exists():
        matches = sorted(JOBS_DIR.glob(f"{job_id}*.json")) if JOBS_DIR.exists() else []
        if len(matches) != 1:
            die(f"no job matches {job_id!r}")
        p = matches[0]
    return json.loads(p.read_text())


def runner_alive(job: dict) -> bool:
    """True if the job's runner process still exists.

    Pids are recycled, so where /proc exists the command line must name the job.
    """
    pid = job.get("runner_pid")
    if not pid:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return False  # someone else's process: the pid was recycled
    try:
        return job["id"].encode() in Path(f"/proc/{pid}/cmdline").read_bytes()
    except OSError:
        return True


def refresh(job: dict) -> dict:
    """Mark a job failed if its runner died without recording a result."""
    if job["status"] == "queued" and now() - job["created_at"] < 60:
        return job  # runner not started yet
    if job["status"] in ("queued", "running") and not runner_alive(job):
        job = json.loads(job_path(job["id"]).read_text())  # re-read: may have just finished
        if job["status"] in ("queued", "running"):
            job["status"] = "failed"
            job["error"] = "runner process exited without recording a result"
            job["finished_at"] = now()
            save_job(job)
    return job


def jobs_for(workspace: str) -> list[dict]:
    if not JOBS_DIR.exists():
        return []
    out = []
    for p in JOBS_DIR.glob("*.json"):
        try:
            job = json.loads(p.read_text())
        except (json.JSONDecodeError, OSError):
            continue
        if job.get("workspace") == workspace:
            out.append(refresh(job))
    return sorted(out, key=lambda j: j["created_at"], reverse=True)


# --------------------------------------------------------------------------
# isolated snapshot: a standalone clone carrying the user's uncommitted work


def is_secret(path: str) -> bool:
    name = path.rsplit("/", 1)[-1]
    return (name == ".env" or name.startswith(".env.")) and not name.endswith((".example", ".sample", ".template"))


def secret_files(base: str, max_depth: int = 4) -> list[str]:
    out = []
    for folder, dirs, files in os.walk(base):
        depth = len(Path(folder).relative_to(base).parts)
        dirs[:] = [d for d in dirs if d != ".git" and d not in DEPENDENCY_DIRS] if depth < max_depth else []
        out += [os.path.join(folder, f) for f in files if is_secret(f)]
    return sorted(out)


def make_snapshot(root: str, job_id: str) -> Path:
    """Clone `root` and copy the uncommitted work in.

    A clone rather than a linked worktree: agy's sandbox does not mount the real
    repository, and a worktree's git commands fail without it. The clone has no
    remote and shares no files with the original, so agy cannot alter it from there.
    """
    snap = SNAPSHOTS_DIR / workspace_key(root) / job_id
    if snap.is_relative_to(root):
        raise RuntimeError(f"the snapshot directory {SNAPSHOTS_DIR} is inside the repository; set AGY_COMPANION_WORKTREES to a directory outside it")
    snap.parent.mkdir(parents=True, exist_ok=True)
    head = git("rev-parse", "HEAD", cwd=root).strip()
    git("clone", "--quiet", "--no-hardlinks", "--no-checkout", root, str(snap), cwd=root)
    git("checkout", "--quiet", "--detach", head, cwd=snap)
    git("fetch", "--quiet", "origin", "+refs/heads/*:refs/heads/*", cwd=snap)
    git("remote", "remove", "origin", cwd=snap)
    patch = git_diff(root, "HEAD")
    if patch.strip():
        git("apply", "--binary", "--whitespace=nowarn", "-", cwd=snap, input=patch)
    untracked = git("ls-files", "--others", "--exclude-standard", "-z", cwd=root)
    for rel in filter(None, untracked.split("\0")):
        src, dst = Path(root) / rel, snap / rel
        if (src.is_symlink() or src.is_file()) and not is_secret(rel):
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst, follow_symlinks=False)  # a link may point at a private file
    return snap


def link_dependencies(root: str, snap: Path) -> list[str]:
    """Symlink git-ignored dependency directories into the snapshot. Returns their real paths."""
    linked = []
    for name in DEPENDENCY_DIRS:
        src = Path(root) / name
        if src.is_dir() and not os.path.lexists(snap / name):
            real = os.path.realpath(src)
            (snap / name).symlink_to(real)
            linked.append(real)
    return linked


def python_homes(root: str) -> list[str]:
    """Where the repo's virtualenvs keep their interpreter, if under $HOME (uv, pyenv).

    agy's sandbox mounts system directories but not these, and without them
    `.venv/bin/python` does not start.
    """
    homes = []
    for name in (".venv", "venv"):
        try:
            cfg = (Path(root) / name / "pyvenv.cfg").read_text()
        except OSError:
            continue
        m = re.search(r"(?m)^home\s*=\s*(.+?)\s*$", cfg)
        # <versions>/<one version>/bin: the versions folder, since <one version> may be a symlink inside it
        versions = Path(m.group(1)).parent.parent if m else None
        if versions and versions.is_relative_to(Path.home()) and versions != Path.home() and str(versions) not in homes:
            homes.append(str(versions))
    return homes


class ChangeTracker:
    """Records what agy changes in the snapshot.

    It uses its own git directory, outside the snapshot: agy can write to the
    snapshot's .git/config, and git runs programs named there.
    """

    def __init__(self, root: str, snap: Path):
        self.snap = snap
        self.git_dir = snap.parent / f"{snap.name}.track"
        git("init", "--quiet", "--bare", str(self.git_dir), cwd=snap)
        exclude = self.git_dir / "info" / "exclude"
        exclude.parent.mkdir(exist_ok=True)
        exclude.write_text("\n".join([*(f"/{n}" for n in (*DEPENDENCY_DIRS, CONTEXT_DIRNAME)), *GENERATED]) + "\n")
        self.repo = (f"--git-dir={self.git_dir}", f"--work-tree={snap}")
        # committed or staged files count even where .gitignore matches them
        tracked = [f for f in git("ls-files", "-z", cwd=root).split("\0") if f and os.path.lexists(snap / f)]
        git(*self.repo, "add", "--force", "--pathspec-from-file=-", "--pathspec-file-nul", cwd=snap,
            input="\0".join(f":(literal){f}" for f in tracked).encode(errors="surrogateescape"))
        self.before = self._tree()

    def _tree(self) -> str:
        git(*self.repo, "add", "--all", ".", cwd=self.snap)
        return git(*self.repo, "write-tree", cwd=self.snap).strip()

    def changes(self) -> list[tuple[str, bytes]]:
        """(path, patch) for every file that differs from the start of the job."""
        after = self._tree()
        names = git(*self.repo, "diff", "--name-only", "--no-renames", "-z", self.before, after, cwd=self.snap)
        diff = git_diff(self.snap, self.before, after, repo=self.repo)
        # one section per file, in the same order as the names; content lines never start with "diff"
        sections = re.split(rb"(?m)^(?=diff --git )", diff)[1:]
        return list(zip(filter(None, names.split("\0")), sections, strict=True))


def remove_snapshot(snap: str | Path) -> None:
    snap = Path(snap)
    if snap.is_relative_to(SNAPSHOTS_DIR) and snap != SNAPSHOTS_DIR:
        shutil.rmtree(snap, ignore_errors=True)
        shutil.rmtree(snap.parent / f"{snap.name}.track", ignore_errors=True)


def apply_changes(root: str, changes: list[tuple[str, bytes]]) -> list[dict]:
    """Apply agy's changes to the user's repository, file by file.

    A file the user changed in the meantime may not match; it is reported and
    left untouched, never forced.
    """
    def apply(patch: bytes) -> subprocess.CompletedProcess:
        # atomic: git apply changes nothing unless every hunk fits
        return subprocess.run(["git", "apply", "--whitespace=nowarn", "-"], cwd=root, input=patch, capture_output=True)

    # All at once first: a file replaced by a directory only applies as a whole.
    all_applied = bool(changes) and apply(b"".join(patch for _, patch in changes)).returncode == 0
    files = []
    for path, patch in changes:
        lines = patch.decode(errors="replace").splitlines()
        entry = {
            "file": path,
            "added": sum(1 for ln in lines if ln.startswith("+") and not ln.startswith("+++ ")),
            "removed": sum(1 for ln in lines if ln.startswith("-") and not ln.startswith("--- ")),
        }
        done = None if all_applied else apply(patch)
        entry["status"] = "applied" if done is None or done.returncode == 0 else "failed"
        if done is not None and done.returncode != 0:
            entry["error"] = done.stderr.decode(errors="replace").strip()[-300:]
        files.append(entry)
    return files


def write_context(snap: Path, text: str) -> str:
    d = snap / CONTEXT_DIRNAME
    d.mkdir(exist_ok=True)
    (d / "CONTEXT.md").write_text(text)
    return f"{CONTEXT_DIRNAME}/CONTEXT.md"


def review_context(root: str, base: str | None) -> tuple[str, bool]:
    """Build the Markdown the reviewer reads. Returns (text, has_changes)."""
    parts = ["# Review context\n"]
    if base:
        merge_base = git("merge-base", base, "HEAD", cwd=root).strip()
        log = git("log", "--oneline", f"{merge_base}..HEAD", cwd=root)
        diff = git("diff", merge_base, cwd=root)  # committed branch work + uncommitted
        parts.append(f"Scope: all changes on this branch relative to `{base}` (merge-base {merge_base[:10]}), including uncommitted edits.\n")
        parts.append(f"## Commits\n```\n{log or '(none)'}\n```\n")
    else:
        diff = git("diff", "HEAD", cwd=root)
        parts.append("Scope: uncommitted changes (staged and unstaged) against HEAD.\n")
    status = git("status", "--short", cwd=root)
    parts.append(f"## git status --short\n```\n{status or '(clean)'}\n```\n")
    untracked = [
        f for f in git("ls-files", "--others", "--exclude-standard", "-z", cwd=root).split("\0") if f
    ]
    if untracked:
        parts.append(
            "## New untracked files (read them directly; they are not in the diff)\n"
            + "\n".join(f"- {f}" for f in untracked)
            + "\n"
        )
    parts.append(f"## Diff\n```diff\n{diff or '(empty)'}\n```\n")
    return "\n".join(parts), bool(diff.strip() or untracked)


# --------------------------------------------------------------------------
# agy invocation


def iter_json_objects(stdout: str):
    """Yield every top-level JSON object in agy output (json or stream-json)."""
    decoder = json.JSONDecoder(strict=False)
    pos = stdout.find("{")
    while pos != -1:
        try:
            obj, end = decoder.raw_decode(stdout, pos)
        except json.JSONDecodeError:
            pos = stdout.find("{", pos + 1)
            continue
        if isinstance(obj, dict):
            yield obj
        pos = stdout.find("{", end)


def rel_to(path: str, prefixes: list[str]) -> str:
    for prefix in prefixes:
        if prefix and path.startswith(prefix.rstrip("/") + "/"):
            return path[len(prefix.rstrip("/")) + 1:]
    return path


def tool_trace(stdout: str) -> list[dict]:
    """Finished tool steps from a stream-json run: name, parameters, and any error.

    A step agy was not allowed to run ends in state ERROR ("permission check
    failed"); it is kept so the trace shows what was denied.
    """
    steps = []
    for obj in iter_json_objects(stdout):
        step = obj.get("step_update") or {}
        if step.get("step_type") == "tool" and step.get("state") in ("DONE", "ERROR"):
            info = step.get("tool_info") or {}
            error = (info.get("error") or {}).get("message") if step.get("state") == "ERROR" else None
            steps.append({
                "tool": info.get("name") or step.get("tool_name") or "?",
                "params": info.get("parameters") or {},
                "error": error or ("failed" if step.get("state") == "ERROR" else None),
            })
    return steps


def is_file(path: Path) -> bool:
    try:
        return path.is_file()
    except (OSError, ValueError):  # e.g. a name longer than the filesystem allows
        return False


def step_path(step: dict) -> str:
    return next((v for k, v in step["params"].items() if "path" in k.lower() and isinstance(v, str)), "")


def opened_files(steps: list[dict], base: str) -> list[str]:
    """Paths, relative to `base` when inside it, of the files agy read.

    Counts the file tool and any existing file named in a shell command, since
    headless agy also reads with cat, sed or git show.
    """
    out = []

    def add(path: str) -> None:
        rel = rel_to(path, [base])
        if rel.startswith(("/", *(f"{d}/" for d in DEPENDENCY_DIRS))):
            return
        if CONTEXT_DIRNAME not in rel and rel not in out and is_file(Path(base) / rel):
            out.append(rel)

    for step in steps:
        if step["error"]:
            continue
        if step["tool"] in READ_TOOLS | WRITE_TOOLS:
            add(step_path(step))
        elif step["tool"] == "run_command":
            for token in re.findall(r"[\w./@+-]+", str(step["params"].get("CommandLine", ""))):
                add(token)
    return out


def denied_steps(steps: list[dict]) -> list[str]:
    """What agy was not allowed to do, one entry per action and target."""
    out = []
    for step in steps:
        m = re.search(r"permission check failed for (\S+) \"(.*?)\"(?::|$)", step["error"] or "", re.S)
        if m:
            target = " ".join(m.group(2).split())
            entry = f"{m.group(1)}({target[:117] + '…' if len(target) > 118 else target})"
            if entry not in out:
                out.append(entry)
    return out


def writes_outside(steps: list[dict], workspace: str) -> list[str]:
    """Files agy wrote with its file tools outside the workspace (its own data and temp dirs aside)."""
    allowed = [os.path.realpath(p) for p in (workspace, AGY_HOME, tempfile.gettempdir())]
    out = []
    for step in steps:
        path = step_path(step)
        if step["tool"] in WRITE_TOOLS and not step["error"] and path:
            real = os.path.realpath(os.path.join(workspace, path))
            if not any(real == a or real.startswith(a + os.sep) for a in allowed) and path not in out:
                out.append(path)
    return out


CITATION_RE = re.compile(r"(?:file://)?([\w./-]+\.\w{1,5})(?:#L|:)\d+")
# Accepts `name`, `"name"` and `'name'`: agy usually quotes dict keys.
IDENT_RE = re.compile(r"`[\"']?([A-Za-z_][\w.]*)[\"']?`")


def check_citations(root: str, text: str, opened: list[str] | None = None, extra_roots: list[str] | None = None) -> dict:
    """Check that backticked identifiers exist, as whole words, in the cited files.

    Only identifiers containing "_" or "." are checked: those are the dict keys,
    parameters and attribute paths agy tends to invent. Misses are split in two:
    `uncited` names exist in a file agy opened, or elsewhere in the repository;
    `missing` names are nowhere, which is the signature of an invented name.
    """
    root_path = Path(root)
    cited = set()
    for match in CITATION_RE.finditer(text):
        path = rel_to(match.group(1), [root])
        if path.startswith("/"):
            # absolute citations count only inside an --add-dir
            if any(path.startswith(d.rstrip("/") + "/") for d in extra_roots or []) and is_file(Path(path)):
                cited.add(path)
        elif is_file(root_path / path):
            cited.add(path)
    if not cited:
        return {"cited_files": [], "checked": 0, "missing": [], "uncited": []}

    def read_all(paths) -> str:
        return "\n".join((root_path / p).read_text(errors="replace") for p in sorted(paths)
                         if is_file(root_path / p) and (root_path / p).stat().st_size < 2_000_000)

    def found(name: str, corpus: str) -> bool:
        return re.search(rf"(?<!\w){re.escape(name.split('.')[-1])}(?!\w)", corpus) is not None

    def in_repo(name: str) -> bool:
        return subprocess.run(
            ["git", "grep", "--untracked", "-qwF", "-e", name.split(".")[-1], "--", ".", f":(exclude){CONTEXT_DIRNAME}"], cwd=root, capture_output=True
        ).returncode == 0

    corpus = read_all(cited)
    names = sorted({
        t for t in IDENT_RE.findall(text)
        if ("_" in t or "." in t) and t.split(".")[0] not in sys.stdlib_module_names and not re.search(r"\.(py|md|json|ts|js|toml|ya?ml|txt|sh|html)$", t)
    })
    misses = [t for t in names if not found(t, corpus)]
    opened_corpus = read_all(set(opened or []) - cited)
    uncited = [t for t in misses if found(t, opened_corpus) or in_repo(t)]
    missing = [t for t in misses if t not in uncited]
    return {"cited_files": sorted(cited), "checked": len(names), "missing": missing, "uncited": uncited}


UNSAFE_ADVICE_RE = re.compile(r"\s*Alternatively, re-run with --dangerously-skip-permissions[^.]*\.", re.I)


def scrub_unsafe_advice(text: str) -> str:
    """Drop agy's own suggestion to bypass permissions from error text.

    agy's denial message ends with "re-run with --dangerously-skip-permissions";
    relayed verbatim, it invites the calling agent to do exactly that.
    """
    return UNSAFE_ADVICE_RE.sub("", text)


# --------------------------------------------------------------------------
# models and quota


def agy_version() -> tuple[int, ...]:
    out = subprocess.run([require_agy(), "--version"], capture_output=True, text=True, stdin=subprocess.DEVNULL).stdout
    m = re.search(r"(\d+)\.(\d+)\.(\d+)", out)
    return tuple(int(x) for x in m.groups()) if m else (0, 0, 0)


def list_models() -> list[str]:
    """Model ids from `agy models`, cached for a day (the call takes a few seconds)."""
    cache = DATA_DIR / "models.json"
    try:
        if now() - cache.stat().st_mtime < 86400:
            return json.loads(cache.read_text())
    except (OSError, ValueError):
        pass
    out = subprocess.run([require_agy(), "models"], capture_output=True, text=True, stdin=subprocess.DEVNULL).stdout
    models = [ln.split()[0] for ln in out.splitlines() if re.match(r"[a-z][\w.-]*-[\w.-]+\s", ln)]
    if models:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        cache.write_text(json.dumps(models))
    return models


def resolve_model(name: str, effort: str | None) -> tuple[str, str | None]:
    """Turn an alias into (model id, effort flag still to pass). Real ids pass through.

    Not every model has every level: "max" and "xhigh" settle for the highest one
    it has, and an alias's own default for "high".
    """
    if name not in MODEL_ALIASES:
        return name, effort
    top = ["max", "xhigh", "high"]
    if effort in top:
        efforts = top[top.index(effort):]
    else:
        efforts = [effort] if effort else [DEFAULT_EFFORT.get(name, "high"), "high"]
    models = list_models()
    for pattern in MODEL_ALIASES[name]:
        for level in efforts:
            rx = re.compile(pattern.replace("{effort}", level))
            match = next((m for m in models if rx.search(m)), None)
            if match:
                return match, None
    raise RuntimeError(f"no model in `agy models` matches the alias {name!r}" + (f" with effort {effort}" if effort else "") + f". Available: {', '.join(models) or 'none'}")


def quota_group(model: str | None) -> str:
    return "3p" if re.match(r"claude|opus|sonnet|gpt", model or "") else "gemini"


def read_quota() -> dict:
    """{group: {window: {"left": fraction, "resets": iso time or None}}} from `agy usage`."""
    try:
        proc = subprocess.run([require_agy(), "usage", "--json"], capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=30)
        groups = json.loads(proc.stdout, strict=False)["command"]["data"]["groups"]
        quota: dict = {}
        for bucket in (b for g in groups for b in g["buckets"]):
            group, window = bucket["id"].rsplit("-", 1)
            quota.setdefault(group, {})[window] = {"left": bucket["remaining_fraction"], "resets": bucket.get("reset_time")}
    except (OSError, ValueError, KeyError, TypeError, subprocess.TimeoutExpired):
        return {}
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    (DATA_DIR / "quota.json").write_text(json.dumps(quota))
    return quota


def quota_left(quota: dict, group: str) -> float | None:
    """Lowest remaining fraction of a group; a window whose reset time has passed counts as full."""
    left = []
    for window in quota.get(group, {}).values():
        try:
            reset = datetime.fromisoformat((window["resets"] or "").replace("Z", "+00:00")).timestamp()
        except ValueError:
            reset = None
        left.append(1.0 if reset and reset < now() else window["left"])
    return min(left) if left else None


def default_model() -> tuple[str | None, str | None]:
    """(model or alias, reason) when the user named none.

    Gemini and Claude models have separate quotas in agy. agy's own default is a
    Gemini model; use Claude if the last job left the Gemini quota nearly empty.
    """
    try:
        quota = json.loads((DATA_DIR / "quota.json").read_text())
    except (OSError, ValueError):
        return None, None
    gemini, other = quota_left(quota, "gemini"), quota_left(quota, "3p")
    if gemini is not None and other is not None and gemini < 0.03 and other > 0.1:
        return "sonnet", f"Gemini quota nearly used up ({gemini:.0%} left)"
    return None, None


def is_quota_error(text: str | None) -> bool:
    return bool(re.search(r"quota (?:limit )?reached|out of quota|exhausted your .*quota|RESOURCE_EXHAUSTED", text or "", re.I))


# --------------------------------------------------------------------------
# agy invocation


def session_settings(workspace: str, isolated: bool, read_dirs: list[str], urls: list[str]) -> dict:
    """settings.json keys for one agy session: the user's rules plus this job's limits.

    `permissions` replaces the user's object, so their rules are copied in. An
    isolated job must not change anything outside its snapshot, so it does not
    get their `write_file` allowances, nor their `command` ones: those let agy
    run a command outside the sandbox. The user's file is never edited.
    """
    try:
        user = json.loads(AGY_SETTINGS.read_text()).get("permissions") or {}
    except (OSError, ValueError, AttributeError):
        user = {}

    def rules(kind: str) -> list[str]:
        return [r for r in user.get(kind) or [] if isinstance(r, str)]

    allow, deny = rules("allow"), rules("deny")
    if isolated:
        # No deny rule for the repo itself: without an allow rule it is out of
        # reach anyway, and a deny would also hide its linked dependencies.
        allow = [r for r in allow if not r.startswith(("write_file(", "command("))]
    for d in read_dirs:
        if Path(d).is_relative_to(workspace):
            continue
        allow.append(f"read_file({d})")
        if not Path(workspace).is_relative_to(d):
            deny.append(f"write_file({d})")
    allow += [f"read_url({u})" for u in urls]
    deny += ["command(git push)", "command(git commit)"]
    # Without a rule, reading a secret file ends the turn; with one, agy moves on.
    for base in {workspace, *read_dirs}:
        if Path(base).name not in DEPENDENCY_DIRS:
            deny += [f"read_file({p})" for p in secret_files(base)]
    permissions = {"allow": list(dict.fromkeys(allow)), "deny": list(dict.fromkeys(deny))}
    if rules("ask"):
        permissions["ask"] = rules("ask")
    return {
        "toolPermission": "proceed-in-sandbox",
        "enableTerminalSandbox": True,
        "allowNonWorkspaceAccess": False,
        "permissions": permissions,
    }


def point_at_snapshot(text: str, root: str, snap: Path) -> str:
    """Rewrite mentions of the real repo path to the snapshot path.

    Word-boundary match so /repo does not hit /repo-2.
    """
    return re.sub(re.escape(root.rstrip("/")) + r"(?![\w-])(?!\.\w)", str(snap), text)


def workspace_notes(job: dict, root: str, snap: Path | None, linked: list[str]) -> str:
    notes = ""
    if job.get("add_dirs"):
        notes += "\n\nExtra directories you may READ, never write (cite them as absolute path:line):\n" + "\n".join(f"- {d}" for d in job["add_dirs"])
    if job.get("allow_urls"):
        notes += "\n\nSites the shell can reach in this job, with `curl -sSL <url>`: " + ", ".join(job["allow_urls"]) + ". You also have search_web."
    if snap:
        notes += (
            f"\n\nWorkspace: {snap} is a copy of the repository {root}, with the user's uncommitted changes included. "
            f"Use paths under it, or relative ones, not paths under {root}."
        )
    if linked:
        notes += (
            " Its installed dependencies (" + ", ".join(Path(p).name for p in linked) + ") are read-only links to the original's, so do not install packages. "
            "For Python, run `.venv/bin/python -m pytest` from the workspace: a bare `pytest` may import the original code through an editable install."
        )
    return notes


def build_agy_cmd(job: dict, settings: dict) -> list[str]:
    cmd = [
        require_agy(), "--input-format", "stream-json", "--output-format", "stream-json",
        "--mode", "accept-edits", "--sandbox", "--settings", json.dumps(settings),
    ]
    if job.get("model"):
        cmd += ["--model", job["model"]]
    if job.get("effort"):
        cmd += ["--effort", job["effort"]]
    if job.get("resume_conversation"):
        cmd += ["--conversation", job["resume_conversation"]]
    return cmd


def iter_events(stream, log):
    """Yield the JSON events of a running agy, copying its output to `log`.

    Usually one event per line, but agy has emitted raw newlines inside strings,
    so a line that does not parse is kept until the next ones complete it.
    """
    pending = ""
    for line in stream:
        log.write(line)
        log.flush()
        for candidate in ([pending + line, line] if pending else [line]):
            try:
                event = json.loads(candidate, strict=False)
            except json.JSONDecodeError:
                continue
            pending = ""
            if isinstance(event, dict):
                yield event
            break
        else:
            pending = pending + line if pending or line.startswith("{") else ""


def kill_group(pid: int) -> None:
    try:
        os.killpg(pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass


def run_agy(job: dict, prompt: str, cwd: str, settings: dict, log_path: Path, err_path: Path, timeout: int = MAX_JOB_SECONDS) -> dict:
    """One agy session. Returns {"result", "exit_code", "nudges", "timed_out"}.

    When a denied action leaves a turn without an answer, agy is told in the
    same session to go on without it. The denial stands.
    """
    out: dict = {"result": None, "nudges": 0, "timed_out": False}
    with open(log_path, "a") as log, open(err_path, "a") as err:
        proc = subprocess.Popen(
            build_agy_cmd(job, settings), cwd=cwd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=err,
            text=True, encoding="utf-8", errors="replace", start_new_session=True,
        )

        # agy has its own process group, so stopping it also stops the commands it started

        def on_term(*_) -> None:  # /agy:cancel
            kill_group(proc.pid)
            sys.exit(143)

        signal.signal(signal.SIGTERM, on_term)

        def send(text: str) -> None:
            proc.stdin.write(json.dumps({"event": "user", "message": {"content": text}}) + "\n")
            proc.stdin.flush()

        def expire() -> None:
            out["timed_out"] = True
            kill_group(proc.pid)

        timer = threading.Timer(timeout, expire)
        timer.start()
        try:
            send(prompt)
            for event in iter_events(proc.stdout, log):
                if event.get("event") != "result":
                    continue
                result = out["result"] = event.get("result") or {}
                answered = (result.get("response") or "").strip()
                if result.get("status") == "SUCCESS" and not answered and result.get("denied_actions") and out["nudges"] < MAX_NUDGES:
                    out["nudges"] += 1
                    send(NUDGE)
                else:
                    proc.stdin.close()
        except BrokenPipeError:
            pass  # agy exited early; its result or stderr says why
        finally:
            out["exit_code"] = proc.wait()
            timer.cancel()
            kill_group(proc.pid)
    return out


def build_prompt(job: dict, root: str, snap: Path | None, linked: list[str]) -> str:
    request = point_at_snapshot(job["prompt"], root, snap) if snap and job["prompt"] else job["prompt"]
    notes = workspace_notes(job, root, snap, linked)
    if job["kind"] in ("review", "adversarial-review"):
        template = REVIEW_PROMPT if job["kind"] == "review" else ADVERSARIAL_PROMPT
        focus = f"\nExtra focus requested by the user: {request}\n" if request else ""
        return template.format(
            context_file=f"{CONTEXT_DIRNAME}/CONTEXT.md", focus=focus,
            rules=f"{READ_ONLY_RULES}\n\n{EVIDENCE_RULES}{notes}",
        )
    if job.get("as_diff"):
        rules, report = f"{ISOLATED_RULES}\n\n{WRITE_EVIDENCE}", WRITE_REPORT
    elif job["read_only"]:
        rules, report = f"{READ_ONLY_RULES}\n\n{EVIDENCE_RULES}", READ_REPORT
    else:
        rules, report = f"{WRITE_RULES}\n\n{WRITE_EVIDENCE}", WRITE_REPORT
    # "Task:" also keeps a request that starts with "/" from being taken as a slash command
    return f"Task: {request}\n\n{rules}{notes}\n\n{report}"


def run_job(job_id: str) -> None:
    """Runner body. Executes in a detached process group."""
    job = load_job(job_id)
    job.update(status="running", started_at=now(), runner_pid=os.getpid())
    save_job(job)
    root, snap = job["workspace"], None
    try:
        version = agy_version()
        if version < MIN_AGY:
            raise RuntimeError(f"agy {'.'.join(map(str, version))} is too old for this plugin; run `agy update` (needs {'.'.join(map(str, MIN_AGY))} or later)")
        if job.get("model"):
            try:
                job["model"], job["effort"] = resolve_model(job["model"], job.get("effort"))
            except RuntimeError:
                if job.get("model_chosen"):
                    raise
                job["model"] = job["model_note"] = None  # our own pick is not in this plan

        tracker, linked = None, []
        if job["read_only"]:
            snap = SNAPSHOTS_DIR / workspace_key(root) / job_id
            job["worktree"] = str(snap)
            save_job(job)  # so a cancel can clean up
            make_snapshot(root, job_id)
            linked = link_dependencies(root, snap)
            if job.get("as_diff"):
                tracker = ChangeTracker(root, snap)
        workspace = str(snap or root)

        if job["kind"] in ("review", "adversarial-review"):
            ctx_text, has_changes = review_context(root, job.get("base"))
            if not has_changes:
                job.update(status="completed", response="Nothing to review: no changes found in the requested scope.")
                return
            write_context(snap, ctx_text)

        settings = session_settings(workspace, bool(snap), [*(job.get("add_dirs") or []), *linked, *python_homes(root)], job.get("allow_urls") or [])
        logs = DATA_DIR / "logs"
        logs.mkdir(parents=True, exist_ok=True)
        log_path, err_path = logs / f"{job_id}.stdout", logs / f"{job_id}.stderr"

        # `agy usage` takes about 3 s: ask while agy works instead of after it
        quota: dict = {}
        quota_reader = threading.Thread(target=lambda: quota.update(read_quota()), daemon=True)
        quota_reader.start()
        run = run_agy(job, build_prompt(job, root, snap, linked), workspace, settings, log_path, err_path)
        nudges = run["nudges"]
        result = run["result"] or {}
        failure = f"{result.get('error') or ''}\n{err_path.read_text(errors='replace')}"
        if result.get("status") != "SUCCESS" and is_quota_error(failure) and not job.get("model_chosen"):
            # Gemini and Claude models have separate quotas: finish on the other one.
            try:
                fallback = resolve_model("strong" if quota_group(job.get("model")) == "3p" else "sonnet", None)
            except RuntimeError:
                fallback = None  # the plan has only one group: report the quota error
        else:
            fallback = None
        if fallback:
            job["model"], job["effort"] = fallback
            job["model_note"] = "the first model ran out of quota"
            prompt = build_prompt(job, root, snap, linked)
            if result.get("conversation_id"):
                job["resume_conversation"], prompt = result["conversation_id"], QUOTA_RESUME
            run = run_agy(job, prompt, workspace, settings, log_path, err_path)
            nudges += run["nudges"]
            result = run["result"] or {}

        if tracker:  # saved before anything else can fail: these edits exist nowhere else
            changes = tracker.changes()
            patch_path = DATA_DIR / "patches" / f"{job_id}.diff"
            if changes:
                patch_path.parent.mkdir(parents=True, exist_ok=True)
                patch_path.write_bytes(b"".join(patch for _, patch in changes))
                job["patch_path"] = str(patch_path)
        stdout, stderr = log_path.read_text(errors="replace"), err_path.read_text(errors="replace").strip()
        response = result.get("response") or ""
        steps = tool_trace(stdout)
        job.update(
            exit_code=run["exit_code"], nudges=nudges,
            conversation_id=result.get("conversation_id"),
            usage=result.get("usage"), agy_duration_seconds=result.get("duration_seconds"),
            denied=denied_steps(steps), outside_writes=writes_outside(steps, workspace),
            files_read=opened_files(steps, workspace), commands=sum(s["tool"] == "run_command" for s in steps),
            files_written=sorted({rel_to(step_path(s), [workspace]) for s in steps if s["tool"] in WRITE_TOOLS and not s["error"]}),
        )
        if response.strip():
            job["citation_check"] = check_citations(workspace, response, job["files_read"], job.get("add_dirs"))
        # links should point at the user's repo, not at the deleted snapshot
        job["response"] = response.replace(workspace, root)
        if run["timed_out"]:
            job.update(status="failed", error=f"stopped after {MAX_JOB_SECONDS}s (AGY_COMPANION_MAX_SECONDS)")
        elif result.get("status") == "SUCCESS" and response.strip():
            job["status"] = "completed"
        else:
            job.update(status="failed", error=(result.get("error") or stderr or f"agy exited {run['exit_code']} without an answer")[-3000:])
        if tracker and job["status"] == "completed":
            job["patch"] = apply_changes(root, changes)
        quota_reader.join()
        # a job that ran out of quota made the first reading useless for choosing the next model
        job["quota"] = read_quota() if fallback else quota
    except Exception as exc:  # noqa: BLE001 - runner must always record an outcome
        job.update(status="failed", error=f"{type(exc).__name__}: {exc}")
    finally:
        if job["status"] == "failed" and job.get("patch_path") and "patch" not in job:
            job["error"] += f"\nUnfinished changes were NOT applied; they are saved at {job['patch_path']}."
        if job.get("error"):
            job["error"] = scrub_unsafe_advice(job["error"])
        if snap:
            remove_snapshot(snap)
        if job["status"] not in TERMINAL:
            job["status"] = "failed"
        job["finished_at"] = now()
        save_job(job)


def spawn(job: dict) -> None:
    save_job(job)
    log = DATA_DIR / "logs" / f"{job['id']}.runner"
    log.parent.mkdir(parents=True, exist_ok=True)
    # The runner records its own pid; re-saving here would race with it.
    with open(log, "w") as fh:
        subprocess.Popen(
            [sys.executable, os.path.abspath(__file__), "_run", job["id"]],
            stdin=subprocess.DEVNULL, stdout=fh, stderr=fh, start_new_session=True,
        )


# --------------------------------------------------------------------------
# rendering: Claude pays for every line printed here, so details stay on disk


DENIAL_HINTS = {
    "read_file": "to let agy read a directory outside the repo, pass --add-dir <dir>",
    "read_url": "to let agy read a site, pass --allow-url <domain>",
    "command": "a command that must run outside the sandbox (network, system services) needs a command(...) allow rule in ~/.gemini/antigravity-cli/settings.json, which only the user should add",
    "mcp": "MCP tools need an mcp(<server>/<tool>) allow rule in ~/.gemini/antigravity-cli/settings.json, which only the user should add",
}


def render_quota(quota: dict) -> str:
    names = {"gemini": "Gemini", "3p": "Claude/GPT"}
    windows = {"weekly": "week", "5h": "5h"}
    return "; ".join(
        f"{names.get(g, g)} " + ", ".join(f"{w['left']:.0%} {windows.get(k, k)}" for k, w in sorted(ws.items(), reverse=True))
        for g, ws in quota.items()
    )


def render_evidence(check: dict | None) -> list[str]:
    if check is None:
        return []
    if not check["cited_files"]:
        return ["Evidence check: the answer cites no path:line in this repo, so none of its names could be verified."]
    lines = []
    if check["missing"]:
        lines.append(
            f"WARNING — EVIDENCE CHECK: {len(check['missing'])} of {check['checked']} identifiers in the answer "
            f"appear nowhere in the repo: {', '.join(check['missing'])}. Treat them as possibly invented until checked against the code."
        )
    if check.get("uncited"):
        lines.append(f"Evidence note: {', '.join(check['uncited'][:15])} exist in the repo but not in the files cited; the citation next to them may be wrong.")
    if not lines and check["checked"]:
        lines.append(f"Evidence check: all {check['checked']} identifiers found in the cited files.")
    return lines


def render_patch(job: dict) -> list[str]:
    patch = job.get("patch")
    if patch is None or isinstance(patch, dict):  # a dict comes from a job made before 0.7
        return [f"Patch: {patch['saved']}"] if patch and patch.get("saved") else []
    if not patch:
        return ["Changes: agy changed no files."]
    applied = [f for f in patch if f["status"] == "applied"]
    lines = [f"Changes applied to the repo ({len(applied)} of {len(patch)} files): " + (", ".join(f"{f['file']} +{f['added']} -{f['removed']}" for f in applied) or "none")]
    for f in patch:
        if f["status"] != "applied":
            lines.append(f"WARNING — NOT APPLIED to {f['file']} (left untouched): {f.get('error', '')}")
    if len(applied) < len(patch):
        lines.append(f"Full patch: {job['patch_path']}")
    return lines


def render_result(job: dict, full: bool = False) -> str:
    meta = []
    if job.get("model"):
        meta.append(f"model={job['model']}" + (f" ({job['model_note']})" if job.get("model_note") else ""))
    if job.get("usage"):
        meta.append(f"agy_tokens={job['usage'].get('total_tokens')}")
    if job.get("started_at") and job.get("finished_at"):
        meta.append(f"time={job['finished_at'] - job['started_at']:.0f}s")
    lines = [f"agy job {job['id']} ({job['kind']}) — {job['status']}" + ("  " + " ".join(meta) if meta else "")]
    if job.get("quota"):
        lines.append(f"agy quota left when the job started: {render_quota(job['quota'])}")
    if job.get("error"):
        lines.append(f"ERROR: {job['error']}")
    if job.get("outside_writes"):
        lines.append(f"WARNING: agy wrote outside its workspace: {', '.join(job['outside_writes'])}. Check those files.")
    if job.get("denied"):
        shown = "; ".join(job["denied"][:4]) + (f"; and {len(job['denied']) - 4} more" if len(job["denied"]) > 4 else "")
        # denials that only enforce the job's own limits need no fix
        kinds = {d.split("(")[0] for d in job["denied"] if not re.match(r"command\(git (push|commit)|read_file\(.*/\.env", d)}
        hints = [DENIAL_HINTS[k] for k in sorted(kinds) if k in DENIAL_HINTS] if job["status"] == "failed" or job.get("nudges") else []
        lines.append(f"Denied to agy: {shown}." + (" It went on without them." if job["status"] == "completed" else "") + (f" If the task needs them: {'; '.join(hints)}." if hints else ""))
    lines += render_evidence(job.get("citation_check"))
    lines += render_patch(job)
    if job["kind"] == "task" and not job.get("read_only") and job.get("files_written"):
        lines.append(f"Files agy edited: {', '.join(job['files_written'][:20])}" + (" …" if len(job["files_written"]) > 20 else ""))
    response = (job.get("response") or "").rstrip()
    if response:
        lines.append("")
        if full or len(response) <= MAX_REPORT_CHARS:
            lines.append(response)
        else:
            report = DATA_DIR / "reports" / f"{job['id']}.md"
            report.parent.mkdir(parents=True, exist_ok=True)
            report.write_text(response + "\n")
            cut = response.rfind("\n", 0, MAX_REPORT_CHARS)
            lines.append(response[: cut if cut > 0 else MAX_REPORT_CHARS])
            lines.append(f"\n[Report cut at {MAX_REPORT_CHARS} of {len(response)} characters. The rest is in {report}]")
    if full and job.get("files_read"):
        lines += ["", f"Files agy read (from its tool trace), plus {job.get('commands', 0)} shell commands:", *(f"- {f}" for f in job["files_read"])]
    if job.get("conversation_id") and full:
        lines.append(f"Open the conversation: agy --conversation {job['conversation_id']}")
    return "\n".join(lines)


def render_row(job: dict) -> str:
    prompt = (job.get("prompt") or "").replace("\n", " ")
    prompt = (prompt[:60] + "…") if len(prompt) > 60 else prompt
    return f"{job['id']}  {job['status']:<9}  {job['kind']:<18}  {fmt_ts(job['created_at'])}  {prompt}"


def wait_for(job_id: str, seconds: int) -> dict:
    deadline, pause = now() + seconds, 0.1
    while True:
        job = refresh(load_job(job_id))
        if job["status"] in TERMINAL or now() >= deadline:
            return job
        time.sleep(pause)
        pause = min(pause * 1.5, 2)


def finish(job: dict, background: bool, wait: int) -> None:
    spawn(job)
    if background:
        print(f"Started agy job {job['id']} ({job['kind']}) in the background.")
        print(f"Wait for it with `result {job['id']} --wait 540` (/agy:result), or stop it with /agy:cancel.")
        return
    job = wait_for(job["id"], wait)
    if job["status"] in TERMINAL:
        print(render_result(job))
        sys.exit(0 if job["status"] == "completed" else 1)
    print(f"agy job {job['id']} is still running after {wait}s; it continues in the background.")
    print(f"Keep waiting with `result {job['id']} --wait 540` (/agy:result). Do not start it again.")

# --------------------------------------------------------------------------
# commands


def resolve_add_dirs(dirs: list[str] | None) -> list[str]:
    out = []
    for d in dirs or []:
        path = os.path.realpath(os.path.expanduser(d))
        if not os.path.isdir(path):
            die(f"--add-dir {d}: not a directory")
        if path not in out:
            out.append(path)
    return out


def resolve_urls(urls: list[str] | None) -> list[str]:
    for u in urls or []:
        if not re.fullmatch(r"[A-Za-z0-9-]+(\.[A-Za-z0-9-]+)+", u):
            die(f"--allow-url {u}: give a domain such as docs.python.org")
    return list(urls or [])


def new_job(kind: str, args: argparse.Namespace, workspace: str, prompt: str, read_only: bool) -> dict:
    model, note = args.model or os.environ.get("AGY_COMPANION_MODEL") or None, None
    chosen = bool(model)
    if not model:
        model, note = default_model()
    return {
        "id": uuid.uuid4().hex[:8],
        "kind": kind,
        "status": "queued",
        "workspace": workspace,
        "prompt": prompt,
        "read_only": read_only,
        "model": model,
        "model_chosen": chosen,
        "model_note": note,
        "effort": args.effort,
        "base": getattr(args, "base", None),
        "add_dirs": resolve_add_dirs(args.add_dir),
        "allow_urls": resolve_urls(args.allow_url),
        "created_at": now(),
    }


def read_prompt(parts: list[str], required: bool) -> str:
    """The prompt from argv, or from stdin when it is "-" (a heredoc keeps quotes intact).

    A required prompt left out is read from stdin too. An optional one is not:
    stdin may be a pipe that nobody closes, and the read would never end.
    """
    text = " ".join(parts).strip()
    if text == "-" or (required and not text and not sys.stdin.isatty()):
        return sys.stdin.read().strip()
    return text


def cmd_task(args: argparse.Namespace) -> None:
    require_agy()
    prompt = read_prompt(args.prompt, required=True)
    if not prompt:
        die("task needs a prompt describing what agy should do")
    root = repo_root(os.getcwd())
    # both run on a snapshot; --as-diff also brings the changes back
    isolated = args.read_only or args.as_diff
    if isolated and not root:
        die("--read-only and --as-diff need a git repository (they run agy in a disposable clone)")
    workspace = root or os.path.realpath(os.getcwd())
    job = new_job("task", args, workspace, prompt, isolated)
    job["as_diff"] = args.as_diff
    if args.resume:
        prev = next(
            (j for j in jobs_for(workspace) if j["kind"] == "task" and j.get("conversation_id")),
            None,
        )
        if not prev:
            die("--resume: no previous agy task with a conversation in this workspace")
        job["resume_conversation"] = prev["conversation_id"]
    finish(job, args.background, args.wait)


def cmd_review(args: argparse.Namespace, kind: str) -> None:
    require_agy()
    root = repo_root(os.getcwd())
    if not root:
        die("reviews need a git repository")
    job = new_job(kind, args, root, read_prompt(args.focus, required=False), read_only=True)
    finish(job, args.background, args.wait)


def cmd_status(args: argparse.Namespace) -> None:
    if args.job:
        job = refresh(load_job(args.job))
        print(render_row(job))
        print(f"started {fmt_ts(job.get('started_at'))}  finished {fmt_ts(job.get('finished_at'))}")
        return
    root = repo_root(os.getcwd()) or os.path.realpath(os.getcwd())
    jobs = jobs_for(root)[: args.limit]
    if not jobs:
        print("No agy jobs for this workspace.")
        return
    print(f"{'id':<8}  {'status':<9}  {'kind':<18}  {'created':<19}  prompt")
    for job in jobs:
        print(render_row(job))


def latest_finished(root: str) -> dict:
    job = next((j for j in jobs_for(root) if j["status"] in TERMINAL), None)
    if not job:
        die("no finished agy job in this workspace")
    return job


def cmd_result(args: argparse.Namespace) -> None:
    root = repo_root(os.getcwd()) or os.path.realpath(os.getcwd())
    if args.job:
        job = refresh(load_job(args.job))
    else:
        jobs = jobs_for(root)
        # with --wait and no id, the job meant is the one still running
        running = next((j for j in jobs if j["status"] not in TERMINAL), None) if args.wait else None
        job = running or latest_finished(root)
    if args.wait and job["status"] not in TERMINAL:
        job = wait_for(job["id"], args.wait)
    if job["status"] not in TERMINAL:
        print(f"agy job {job['id']} is still {job['status']}.")
        return
    print(render_result(job, args.full))


def cmd_cancel(args: argparse.Namespace) -> None:
    root = repo_root(os.getcwd()) or os.path.realpath(os.getcwd())
    if args.job:
        job = refresh(load_job(args.job))
    else:
        job = next((j for j in jobs_for(root) if j["status"] in ("queued", "running")), None)
        if not job:
            die("no running agy job in this workspace")
    if job["status"] in TERMINAL:
        print(f"agy job {job['id']} already {job['status']}.")
        return
    pid = job.get("runner_pid")
    try:
        os.killpg(os.getpgid(pid), signal.SIGTERM)
    except (ProcessLookupError, TypeError):
        pass
    time.sleep(1)
    job = load_job(job["id"])
    if job.get("worktree"):
        remove_snapshot(job["worktree"])
    job.update(status="cancelled", finished_at=now())
    save_job(job)
    print(f"Cancelled agy job {job['id']}.")


def cmd_setup(_args: argparse.Namespace) -> None:
    exe = shutil.which("agy")
    if not exe:
        print("agy: NOT FOUND on PATH. Install the Antigravity CLI, then run `agy` once to sign in.")
        sys.exit(1)
    version = agy_version()
    print(f"agy: {exe} (version {'.'.join(map(str, version))})")
    if version < MIN_AGY:
        print(f"version: TOO OLD, needs {'.'.join(map(str, MIN_AGY))} or later. Run `agy update`.")
        sys.exit(1)
    (DATA_DIR / "models.json").unlink(missing_ok=True)
    with tempfile.TemporaryDirectory() as tmp:
        log, err = Path(tmp) / "out", Path(tmp) / "err"
        work = Path(tmp) / "work"
        work.mkdir()
        run = run_agy({}, "Run the shell command `echo sandbox-ok`, then reply with exactly what it printed.", str(work),
                      session_settings(str(work), False, [], []), log, err, timeout=180)
        steps, stderr = tool_trace(log.read_text(errors="replace")), err.read_text(errors="replace").strip()
    result = run["result"] or {}
    if result.get("status") != "SUCCESS":
        print("sign-in: FAILED — run `agy` interactively to sign in.")
        print(scrub_unsafe_advice(result.get("error") or stderr)[-1500:])
        sys.exit(1)
    print("sign-in: OK")
    if any(s["tool"] == "run_command" and not s["error"] for s in steps):
        print("sandboxed shell: OK (agy can search the code and run tests)")
    else:
        print("sandboxed shell: NOT AVAILABLE. agy can only read and edit files by path; it cannot search or run tests. See https://antigravity.google/docs/sandbox")
    for alias in MODEL_ALIASES:
        try:
            print(f"--model {alias}: {resolve_model(alias, None)[0]}")
        except RuntimeError:
            print(f"--model {alias}: not in your plan")
    quota = read_quota()
    print(f"quota left: {render_quota(quota) if quota else 'unknown'}")
    print(f"data: {DATA_DIR}; snapshots: {SNAPSHOTS_DIR}")


def main() -> None:
    parser = argparse.ArgumentParser(prog="agy_companion")
    sub = parser.add_subparsers(dest="cmd", required=True)

    def add_run_flags(p: argparse.ArgumentParser) -> None:
        p.add_argument("--model", help=f"alias ({', '.join(MODEL_ALIASES)}) or an id from `agy models`; default: agy's own")
        p.add_argument("--effort", choices=["low", "medium", "high", "xhigh", "max"])
        p.add_argument("--background", action="store_true", help="return immediately with a job id")
        p.add_argument("--wait", type=int, default=DEFAULT_WAIT_SECONDS, help="max seconds to wait in the foreground")
        p.add_argument("--add-dir", action="append", metavar="DIR", help="directory outside the repo agy may read (repeatable)")
        p.add_argument("--allow-url", action="append", metavar="DOMAIN", help="site agy may read in this job (repeatable)")
        p.add_argument("--allow-shell", action="store_true", help=argparse.SUPPRESS)  # before 0.7: the shell is now always on, sandboxed

    p = sub.add_parser("task")
    add_run_flags(p)
    p.add_argument("--read-only", action="store_true", help="run in a disposable clone; your files are never touched")
    p.add_argument(
        "--as-diff", "--isolated", action="store_true", dest="as_diff",
        help="agy edits and tests in a disposable clone; its changes are applied to your repo when it finishes",
    )
    p.add_argument("--resume", action="store_true", help="continue the latest agy task conversation in this workspace")
    p.add_argument("prompt", nargs=argparse.REMAINDER)

    for name in ("review", "adversarial-review"):
        p = sub.add_parser(name)
        add_run_flags(p)
        p.add_argument("--base", help="review the branch against this ref instead of uncommitted changes")
        p.add_argument("focus", nargs=argparse.REMAINDER)

    p = sub.add_parser("status")
    p.add_argument("job", nargs="?")
    p.add_argument("--limit", type=int, default=10)
    p = sub.add_parser("result")
    p.add_argument("job", nargs="?")
    p.add_argument("--wait", type=int, default=0, help="wait up to this many seconds for a running job")
    p.add_argument("--full", action="store_true", help="print the whole report and the list of files read")
    sub.add_parser("cancel").add_argument("job", nargs="?")
    sub.add_parser("setup")
    sub.add_parser("_run").add_argument("job")

    args = parser.parse_args()
    if args.cmd == "_run":
        run_job(args.job)
    elif args.cmd == "task":
        cmd_task(args)
    elif args.cmd in ("review", "adversarial-review"):
        cmd_review(args, args.cmd)
    else:
        {"status": cmd_status, "result": cmd_result, "cancel": cmd_cancel, "setup": cmd_setup}[args.cmd](args)


if __name__ == "__main__":
    main()
