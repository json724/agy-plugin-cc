"""Tests for the companion runtime, with a fake agy. Run: python3 -m unittest discover tests"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
SCRIPT = HERE.parent / "scripts" / "agy_companion.py"


class CompanionTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name).resolve()
        (self.tmp / "bin").mkdir()
        shutil.copy(HERE / "fake_agy.py", self.tmp / "bin" / "agy")
        (self.tmp / "bin" / "agy").chmod(0o755)
        self.settings = self.tmp / "settings.json"
        self.settings.write_text(json.dumps({"permissions": {
            "allow": ["command(git log)", "write_file(/somewhere)"], "deny": ["command(rm)"]}}))
        self.env = {
            **os.environ, "PATH": f"{self.tmp / 'bin'}:{os.environ['PATH']}", "HOME": str(self.tmp / "home"),
            "CLAUDE_PLUGIN_DATA": str(self.tmp / "data"), "AGY_COMPANION_WORKTREES": str(self.tmp / "snaps"),
            "AGY_SETTINGS": str(self.settings), "FAKE_AGY_LOG": str(self.tmp / "agy.log"),
            "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t",
            # setUp's own temp dir is under the system one, where writes are allowed
            "TMPDIR": str(self.tmp / "tmpdir"),
        }
        self.env.pop("AGY_COMPANION_MODEL", None)
        (self.tmp / "home").mkdir()
        (self.tmp / "tmpdir").mkdir()
        self.repo = self.tmp / "repo"
        self.repo.mkdir()
        (self.repo / "a.txt").write_text("one\na_name\nthree\n")
        (self.repo / "gone.txt").write_text("other_name\n")
        (self.repo / ".gitignore").write_text(".env\nnode_modules/\n")
        self.git("init", "-q", "-b", "main")
        self.git("add", "-A")
        self.git("commit", "-qm", "init")
        (self.repo / ".env").write_text("SECRET=1\n")

    def git(self, *args):
        return subprocess.run(["git", *args], cwd=self.repo, env=self.env, check=True, capture_output=True, text=True).stdout

    def run_cli(self, *args, scenario="ok", stdin=None, **env):
        io = {"input": stdin} if stdin is not None else {"stdin": subprocess.DEVNULL}
        return subprocess.run(
            [sys.executable, str(SCRIPT), *args], cwd=self.repo, env={**self.env, "FAKE_AGY_SCENARIO": scenario, **env},
            capture_output=True, text=True, timeout=60, **io)

    def log(self, key):
        return [e[key] for e in map(json.loads, (self.tmp / "agy.log").read_text().splitlines()) if key in e]

    def sessions(self):
        return [a for a in self.log("argv") if "--input-format" in a]

    def session_permissions(self):
        argv = self.sessions()[-1]
        return json.loads(argv[argv.index("--settings") + 1])["permissions"]

    def test_as_diff_applies_exact_changes_and_cleans_up(self):
        (self.repo / "untracked.txt").write_text("mine\n")
        out = self.run_cli("task", "--as-diff", "edit", scenario="edit")
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
        self.assertEqual((self.repo / "a.txt").read_text(), "one\nTWO\nthree\n")
        self.assertEqual((self.repo / "new dir" / "ñ.txt").read_text(), "new\n")
        self.assertFalse((self.repo / "gone.txt").exists())
        self.assertEqual((self.repo / "untracked.txt").read_text(), "mine\n")
        self.assertIn("(3 of 3 files)", out.stdout)
        self.assertEqual([p for p in (self.tmp / "snaps").rglob("*") if p.is_file()], [])
        self.assertFalse(Path(f"{self.tmp / 'agy.log'}.pwned").exists(), "agy's git config ran a program")

    def test_as_diff_leaves_out_uncommitted_work_from_the_patch(self):
        (self.repo / "a.txt").write_text("one\na_name\nthree\nmy edit\n")
        self.run_cli("task", "--as-diff", "edit", scenario="edit")
        patch = next((self.tmp / "data" / "patches").iterdir()).read_text()
        self.assertIn("-my edit", patch)  # relative to the user's uncommitted version, not to HEAD
        self.assertEqual((self.repo / "a.txt").read_text(), "one\nTWO\nthree\n")

    def test_read_only_never_changes_the_repo(self):
        out = self.run_cli("task", "--read-only", "look", scenario="edit")
        self.assertEqual(out.returncode, 0, out.stdout)
        self.assertEqual(self.git("status", "--short"), "")

    def test_isolated_session_rules(self):
        self.run_cli("task", "--read-only", "--allow-url", "docs.python.org", "look")
        perms = self.session_permissions()
        self.assertIn("command(rm)", perms["deny"])  # the user's own rule survives
        self.assertNotIn("command(git log)", perms["allow"])  # would run outside the sandbox
        self.assertNotIn("write_file(/somewhere)", perms["allow"])
        self.assertFalse([p for p in perms["allow"] if str(self.repo) in p])
        self.assertNotIn(f"read_file({self.repo})", perms["allow"])
        self.assertIn("read_url(docs.python.org)", perms["allow"])
        argv = self.sessions()[-1]
        self.assertEqual(argv[argv.index("--mode") + 1], "accept-edits")
        self.assertIn("--sandbox", argv)
        self.assertNotIn("--dangerously-skip-permissions", argv)

    def test_direct_session_rules(self):
        (self.repo / "apps" / "api").mkdir(parents=True)
        for name in (".env.local", ".env.example"):
            (self.repo / "apps" / "api" / name).write_text("X=1")
        extra = self.tmp / "sibling"
        extra.mkdir()
        self.run_cli("task", "--add-dir", str(extra), "work")
        perms = self.session_permissions()
        self.assertNotIn(f"write_file({self.repo})", perms["deny"])
        self.assertIn("command(git log)", perms["allow"])
        self.assertIn(f"read_file({self.repo}/.env)", perms["deny"])
        self.assertIn(f"read_file({self.repo}/apps/api/.env.local)", perms["deny"])
        self.assertNotIn(f"read_file({self.repo}/apps/api/.env.example)", perms["deny"])
        self.assertIn(f"write_file({extra})", perms["deny"])
        self.assertIn(f"read_file({extra})", perms["allow"])
        self.assertIn("command(git push)", perms["deny"])

    def test_denied_turn_is_continued(self):
        out = self.run_cli("task", "x", scenario="denied")
        self.assertEqual(out.returncode, 0, out.stdout)
        self.assertIn("Done without it", out.stdout)
        self.assertIn("read_file(/etc/x)", out.stdout)
        self.assertEqual(len(self.sessions()), 1)

    def test_endless_denials_end_in_failure(self):
        out = self.run_cli("task", "x", scenario="denied-forever")
        self.assertEqual(out.returncode, 1)
        self.assertIn("--add-dir", out.stdout)
        self.assertEqual(len(self.log("prompt")), 4)

    def test_quota_error_moves_to_the_other_group(self):
        out = self.run_cli("task", "x", scenario="quota")
        self.assertEqual(out.returncode, 0, out.stdout)
        self.assertIn("model=claude-sonnet-5-5-high", out.stdout)
        self.assertIn("--conversation", self.sessions()[-1])

    def test_quota_error_respects_a_chosen_model(self):
        out = self.run_cli("task", "--model", "strong", "x", scenario="quota")
        self.assertEqual(out.returncode, 1)
        self.assertIn("Individual quota reached", out.stdout)
        self.assertEqual(len(self.sessions()), 1)

    def test_empty_gemini_quota_picks_claude_for_the_next_job(self):
        self.run_cli("task", "x", FAKE_AGY_GEMINI_LEFT="0.01")
        self.assertNotIn("--model", self.sessions()[-1])
        self.run_cli("task", "x")
        self.assertIn("claude-sonnet-5-5-high", self.sessions()[-1])
        (self.tmp / "data" / "models.json").unlink()
        self.run_cli("task", "x", scenario="only-gemini", FAKE_AGY_GEMINI_LEFT="0.01")
        self.assertNotIn("--model", self.sessions()[-1])

    def test_quota_error_is_reported_when_there_is_no_other_group(self):
        out = self.run_cli("task", "x", scenario="quota-only-gemini")
        self.assertIn("Individual quota reached", out.stdout)

    def test_committed_but_ignored_files_are_part_of_the_patch(self):
        (self.repo / ".gitignore").write_text(".env\nbuild/\n")
        (self.repo / "build").mkdir()
        (self.repo / "build" / "conf.js").write_text("original\n")
        self.git("add", "-f", ".gitignore", "build/conf.js")
        self.git("commit", "-qm", "vendored")
        self.run_cli("task", "--as-diff", "edit", scenario="edit")
        self.assertEqual((self.repo / "build" / "conf.js").read_text(), "edited\n")
        self.assertFalse((self.repo / "__pycache__").exists())

    def test_a_file_and_a_folder_can_swap_places(self):
        (self.repo / "folder").mkdir()
        (self.repo / "folder" / "x.txt").write_text("x\n")
        self.git("add", "-A")
        self.git("commit", "-qm", "folder")
        out = self.run_cli("task", "--as-diff", "swap", scenario="swap")
        self.assertIn("(4 of 4 files)", out.stdout)
        self.assertEqual((self.repo / "gone.txt" / "inner.txt").read_text(), "in\n")
        self.assertEqual((self.repo / "folder").read_text(), "now a file\n")

    def test_a_file_changed_meanwhile_is_left_alone(self):
        sys.path.insert(0, str(SCRIPT.parent))
        import agy_companion
        agy_companion.SNAPSHOTS_DIR = self.tmp / "snaps"
        snap = agy_companion.make_snapshot(str(self.repo), "job")
        tracker = agy_companion.ChangeTracker(str(self.repo), snap)
        for name in ("a.txt", "gone.txt"):
            (snap / name).write_text("agy\n")
        (self.repo / "a.txt").write_text("mine\n")
        files = agy_companion.apply_changes(str(self.repo), tracker.changes())
        self.assertEqual({f["file"]: f["status"] for f in files}, {"a.txt": "failed", "gone.txt": "applied"})
        self.assertEqual((self.repo / "a.txt").read_text(), "mine\n")

    def test_staged_ignored_files_are_part_of_the_patch(self):
        (self.repo / ".gitignore").write_text("build/\n")
        (self.repo / "build").mkdir()
        (self.repo / "build" / "conf.js").write_text("original\n")
        self.git("add", "-f", "build/conf.js")
        self.run_cli("task", "--as-diff", "edit", scenario="edit")
        self.assertEqual((self.repo / "build" / "conf.js").read_text(), "edited\n")

    def test_timeout_and_cancel_stop_agy_and_its_children(self):
        started = time.time()
        out = self.run_cli("task", "x", scenario="hang", AGY_COMPANION_MAX_SECONDS="2")
        self.assertIn("stopped after 2s", out.stdout)
        self.run_cli("task", "--background", "--read-only", "x", scenario="hang")
        while not self.sessions()[1:]:
            time.sleep(0.1)
        self.assertIn("Cancelled", self.run_cli("cancel").stdout)
        self.assertEqual([p for p in (self.tmp / "snaps").rglob("*") if p.is_file()], [])
        self.assertLess(time.time() - started, 30)

    def test_snapshots_inside_the_repo_are_refused(self):
        out = self.run_cli("task", "--read-only", "x", AGY_COMPANION_WORKTREES=".snaps")
        self.assertIn("inside the repository", out.stdout)

    def test_results_of_older_versions_still_print(self):
        jobs = self.tmp / "data" / "jobs"
        jobs.mkdir(parents=True)
        (jobs / "0ld.json").write_text(json.dumps({
            "id": "0ld", "kind": "task", "status": "completed", "workspace": str(self.repo), "prompt": "x", "created_at": 1,
            "response": "old report", "files_read": ["view_file a.txt"], "patch": {"saved": "/x.diff", "files": [{"file": "a", "status": "applied"}]}}))
        self.assertIn("old report", self.run_cli("result", "0ld", "--full").stdout)

    def test_edits_of_a_crashed_job_are_saved_not_applied(self):
        out = self.run_cli("task", "--as-diff", "edit", scenario="edit-crash")
        self.assertEqual(out.returncode, 1)
        self.assertIn("NOT applied; they are saved at", out.stdout)
        self.assertIn("+half done", next((self.tmp / "data" / "patches").iterdir()).read_text())
        self.assertEqual(self.git("status", "--short"), "")

    def test_snapshot_does_not_copy_what_a_symlink_points_to(self):
        secret = self.tmp / "credentials"
        secret.write_text("token")
        (self.repo / "link.cfg").symlink_to(secret)
        sys.path.insert(0, str(SCRIPT.parent))
        import agy_companion
        agy_companion.SNAPSHOTS_DIR = self.tmp / "snaps"
        snap = agy_companion.make_snapshot(str(self.repo), "job")
        self.assertTrue((snap / "link.cfg").is_symlink())
        self.assertFalse((snap / ".env").exists())
        self.assertEqual(max(p.stat().st_nlink for p in (snap / ".git" / "objects").rglob("*") if p.is_file()), 1)

    def test_names_only_in_the_review_context_count_as_missing(self):
        sys.path.insert(0, str(SCRIPT.parent))
        import agy_companion
        (self.repo / ".agy-context").mkdir()
        (self.repo / ".agy-context" / "CONTEXT.md").write_text("-deleted_name = 2\n")
        check = agy_companion.check_citations(str(self.repo), "`deleted_name` a.txt:1 " + "y" * 5000 + ".py:1")
        self.assertEqual(check["missing"], ["deleted_name"])

    def test_aliases_and_effort(self):
        self.run_cli("task", "--model", "strong", "--effort", "low", "x")
        self.assertIn("gemini-4-neon-low", self.sessions()[-1])
        self.assertNotIn("--effort", self.sessions()[-1])
        self.run_cli("task", "--model", "fast", "x")
        self.assertIn("gemini-helium-medium", self.sessions()[-1])
        self.run_cli("task", "--model", "opus", "--effort", "max", "x")
        self.assertIn("claude-opus-5-5-high", self.sessions()[-1])  # the highest it has
        out = self.run_cli("task", "--model", "opus", "--effort", "low", "x")
        self.assertIn("no model", out.stdout)

    def test_dependencies_are_linked_and_stay_out_of_the_patch(self):
        (self.repo / "node_modules").mkdir()
        (self.repo / "node_modules" / "x.js").write_text("1")
        out = self.run_cli("task", "--as-diff", "edit", scenario="edit")
        self.assertNotIn("node_modules", out.stdout)
        self.assertTrue((self.repo / "node_modules" / "x.js").exists(), "cleanup followed the link")
        self.assertIn(f"write_file({self.repo}/node_modules)", self.session_permissions()["deny"])

    def test_virtualenv_interpreter_is_readable_in_both_modes(self):
        versions = self.tmp / "home" / ".local" / "share" / "uv" / "python"
        (self.repo / ".venv").mkdir()
        (self.repo / ".venv" / "pyvenv.cfg").write_text(f"home = {versions}/cpython-3.13/bin\nversion = 3.13\n")
        (self.repo / ".gitignore").write_text(".venv\n")
        for flags in (["--read-only"], []):
            self.run_cli("task", *flags, "x")
            self.assertIn(f"read_file({versions})", self.session_permissions()["allow"])
            self.assertIn(f"write_file({versions})", self.session_permissions()["deny"])

    def test_snapshot_from_a_linked_worktree(self):
        linked = self.tmp / "linked"
        self.git("worktree", "add", "-q", "-b", "side", str(linked))
        self.repo = linked
        out = self.run_cli("task", "--as-diff", "edit", scenario="edit")
        self.assertEqual(out.returncode, 0, out.stdout)
        self.assertEqual((linked / "a.txt").read_text(), "one\nTWO\nthree\n")

    def test_output_details(self):
        self.assertIn("line two", self.run_cli("task", "x", scenario="raw-newline").stdout)
        crash = self.run_cli("task", "x", scenario="crash")
        self.assertIn("boom", crash.stdout)
        self.assertNotIn("dangerously", crash.stdout)
        outside = self.run_cli("task", "x", scenario="outside", FAKE_AGY_OUTSIDE=str(self.tmp / "elsewhere.txt"))
        self.assertIn("WARNING: agy wrote outside", outside.stdout)
        self.assertIn("too old", self.run_cli("task", "x", scenario="old").stdout)

    def test_long_reports_are_cut_and_saved(self):
        out = self.run_cli("task", "x", scenario="long")
        self.assertLess(len(out.stdout), 13000)
        report = next((self.tmp / "data" / "reports").iterdir())
        self.assertGreater(report.stat().st_size, 40000)
        self.assertGreater(len(self.run_cli("result", "--full").stdout), 40000)

    def test_evidence_check(self):
        out = self.run_cli("task", "x", scenario="names")
        self.assertRegex(out.stdout, r"appear nowhere in the repo: made_up_name\.")
        self.assertIn("Evidence note: other_name", out.stdout)

    def test_review_and_background(self):
        self.assertIn("Nothing to review", self.run_cli("review").stdout)
        (self.repo / "a.txt").write_text("changed\n")
        started = self.run_cli("review", "--background")
        self.assertIn("Started agy job", started.stdout)
        self.assertIn("All good", self.run_cli("result", "--wait", "30").stdout)

    def test_recycled_pid_does_not_keep_a_job_running(self):
        jobs = self.tmp / "data" / "jobs"
        jobs.mkdir(parents=True)
        (jobs / "deadbeef.json").write_text(json.dumps({
            "id": "deadbeef", "kind": "task", "status": "running", "workspace": str(self.repo),
            "prompt": "x", "created_at": time.time(), "runner_pid": os.getpid()}))
        self.assertIn("failed", self.run_cli("status", "deadbeef").stdout)

    def test_stdin_prompt_preserves_quotes_and_newlines(self):
        prompt = "Fix user's parser: don't break on \"quotes\", $vars or `backticks`.\nLine 2."
        out = self.run_cli("task", "--read-only", stdin=prompt)
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
        self.assertIn(prompt, self.log("prompt")[-1])
        (self.repo / "a.txt").write_text("changed\n")
        rev = self.run_cli("review", "-", stdin="Check user's edge case")
        self.assertEqual(rev.returncode, 0, rev.stdout + rev.stderr)
        self.assertIn("Check user's edge case", self.log("prompt")[-1])

    def test_review_without_focus_ignores_stdin(self):
        (self.repo / "a.txt").write_text("changed\n")
        proc = subprocess.Popen([sys.executable, str(SCRIPT), "review"], cwd=self.repo, env=self.env,
                                stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
        self.addCleanup(proc.stdin.close)
        self.addCleanup(proc.stdout.close)
        self.addCleanup(proc.kill)
        self.assertEqual(proc.wait(timeout=20), 0)  # the pipe is still open

    def test_quota_is_read_while_agy_works(self):
        out = self.run_cli("task", "x", FAKE_AGY_USAGE_SECONDS="2", FAKE_AGY_TURN_SECONDS="2")
        self.assertIn("agy quota left when the job started: Gemini 90% week", out.stdout)
        job = json.loads(next((self.tmp / "data" / "jobs").glob("*.json")).read_text())
        self.assertLess(job["finished_at"] - job["started_at"], 3.5)


if __name__ == "__main__":
    unittest.main()
