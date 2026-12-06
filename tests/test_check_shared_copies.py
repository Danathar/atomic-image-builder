"""Tests for scripts/check_shared_copies.py and the nightly step that calls it.

#966: a sibling's copy of tests/fixtures/gate-refusal-corpus.json passes when
it equals the current file or any version committed here in the last 7 days,
and fails only when it equals none of them.

What is real: a git repository built for each case, with every commit dated
by GIT_COMMITTER_DATE, so the script's `git log --since` runs for real. The
sibling's copy arrives as the sha256 the workflow would have fetched.
"""

from __future__ import annotations

import importlib.util
import io
import os
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from _workflow_steps import step_run_body, step_with

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "scripts/check_shared_copies.py"
NIGHTLY = ROOT / ".github/workflows/nightly-compliance.yml"
CORPUS = "tests/fixtures/gate-refusal-corpus.json"
STEP = "Compare every copy with its original"

NOW = datetime(2026, 12, 5, 12, 0, 0, tzinfo=timezone.utc)

spec = importlib.util.spec_from_file_location("check_shared_copies", SCRIPT)
shared = importlib.util.module_from_spec(spec)
spec.loader.exec_module(shared)


def git_env(when: datetime) -> dict[str, str]:
    env = dict(os.environ)
    env.update(
        GIT_CONFIG_GLOBAL=os.devnull,
        GIT_CONFIG_NOSYSTEM="1",
        GIT_AUTHOR_NAME="t",
        GIT_AUTHOR_EMAIL="t@example.invalid",
        GIT_COMMITTER_NAME="t",
        GIT_COMMITTER_EMAIL="t@example.invalid",
        GIT_AUTHOR_DATE=when.isoformat(),
        GIT_COMMITTER_DATE=when.isoformat(),
    )
    return env


class Repo:
    """A throwaway repository whose history of CORPUS is written by the case."""

    def __init__(self, path: Path) -> None:
        self.path = path
        path.mkdir(parents=True)
        self.run("init", "-q", env=git_env(NOW))

    def run(self, *args: str, env: dict[str, str]) -> None:
        subprocess.run(["git", "-C", str(self.path), *args], env=env, check=True, capture_output=True)

    def commit(self, content: str, days_ago: float) -> str:
        """Write CORPUS as `content` in a commit dated `days_ago` before NOW."""
        env = git_env(NOW - timedelta(days=days_ago))
        target = self.path / CORPUS
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
        self.run("add", CORPUS, env=env)
        self.run("-c", "commit.gpgsign=false", "commit", "-q", "-m", f"corpus {content}", env=env)
        return shared.sha256_hex(content.encode())

    def delete(self, days_ago: float) -> None:
        env = git_env(NOW - timedelta(days=days_ago))
        self.run("rm", "-q", CORPUS, env=env)
        self.run("-c", "commit.gpgsign=false", "commit", "-q", "-m", "drop corpus", env=env)


class CaseBase(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.repo = Repo(self.tmp / "repo")

    def check(self, *copies: tuple[str, str], days: int | None = None) -> tuple[int, str]:
        """Run main() as the workflow does; return its status and printed lines."""
        argv = ["--root", str(self.repo.path)]
        if days is not None:
            argv += ["--days", str(days)]
        stdin = io.StringIO("".join(f"{label} {digest}\n" for label, digest in copies))
        out = io.StringIO()
        real = sys.stdout
        sys.stdout = out
        try:
            status = shared.main(argv, stdin=stdin, now=NOW)
        finally:
            sys.stdout = real
        return status, out.getvalue()


class GracePeriodTests(CaseBase):
    """The three cases the owner named on #966, plus the edges around them."""

    def setUp(self) -> None:
        super().setUp()
        # History: a version from 10 days ago, one from 3 days ago, then the
        # current file from yesterday.
        self.ten_days_old = self.repo.commit("v1", 10)
        self.three_days_old = self.repo.commit("v2", 3)
        self.current = self.repo.commit("v3", 1)

    def test_a_copy_equal_to_a_three_day_old_version_passes(self) -> None:
        status, output = self.check(("Danathar/appbox", self.three_days_old))
        self.assertEqual((status, output), (0, ""))

    def test_a_copy_equal_to_a_ten_day_old_version_fails(self) -> None:
        status, output = self.check(("Danathar/appbox", self.ten_days_old))
        self.assertEqual(status, 1)
        self.assertIn(f"::error::Danathar/appbox {CORPUS} is {self.ten_days_old}", output)

    def test_a_copy_matching_no_version_fails(self) -> None:
        unrelated = shared.sha256_hex(b"never committed")
        status, output = self.check(("Danathar/appbox", unrelated))
        self.assertEqual(status, 1)
        self.assertIn(f"::error::Danathar/appbox {CORPUS} is {unrelated}", output)

    def test_a_copy_equal_to_the_current_file_passes(self) -> None:
        self.assertEqual(self.check(("Danathar/appbox", self.current)), (0, ""))

    def test_a_copy_that_could_not_be_fetched_fails(self) -> None:
        status, output = self.check(("Danathar/appbox", "missing"))
        self.assertEqual(status, 1)
        self.assertIn("Danathar/appbox", output)
        self.assertIn("is missing;", output)

    def test_the_failure_names_the_current_digest_and_the_window(self) -> None:
        _, output = self.check(("Danathar/appbox", self.ten_days_old))
        self.assertIn(f"the current file ({self.current})", output)
        self.assertIn("the last 7 days", output)

    def test_every_stale_copy_is_reported_and_the_fresh_ones_are_not(self) -> None:
        status, output = self.check(
            ("Danathar/fresh", self.three_days_old),
            ("Danathar/old", self.ten_days_old),
            ("Danathar/odd", "missing"),
        )
        self.assertEqual(status, 1)
        self.assertNotIn("Danathar/fresh", output)
        self.assertIn("Danathar/old", output)
        self.assertIn("Danathar/odd", output)

    def test_the_window_is_the_days_argument(self) -> None:
        self.assertEqual(self.check(("Danathar/appbox", self.ten_days_old), days=14), (0, ""))
        status, _ = self.check(("Danathar/appbox", self.three_days_old), days=2)
        self.assertEqual(status, 1)

    def test_an_empty_list_of_copies_passes(self) -> None:
        self.assertEqual(self.check(), (0, ""))

    def test_a_working_tree_edit_is_the_current_file(self) -> None:
        # What the job compares against is the checked-out file, as before.
        (self.repo.path / CORPUS).write_text("v4", encoding="utf-8")
        self.assertEqual(self.check(("Danathar/appbox", shared.sha256_hex(b"v4"))), (0, ""))

    def test_a_commit_that_deleted_the_file_holds_no_version(self) -> None:
        self.repo.delete(2)
        self.repo.commit("v4", 0.5)
        self.assertEqual(self.check(("Danathar/appbox", self.three_days_old)), (0, ""))
        self.assertEqual(self.check(("Danathar/appbox", self.ten_days_old))[0], 1)


class CannotCompareTests(CaseBase):
    def test_a_shallow_checkout_is_an_error_not_a_pass(self) -> None:
        self.repo.commit("v1", 3)
        self.repo.commit("v2", 1)
        clone = self.tmp / "clone"
        subprocess.run(
            ["git", "clone", "-q", "--depth", "1", self.repo.path.as_uri(), str(clone)],
            check=True,
            capture_output=True,
        )
        out = io.StringIO()
        real = sys.stdout
        sys.stdout = out
        try:
            status = shared.main(["--root", str(clone)], stdin=io.StringIO(""), now=NOW)
        finally:
            sys.stdout = real
        self.assertEqual(status, 2)
        self.assertIn("shallow", out.getvalue())

    def test_a_directory_that_is_not_a_repository_is_an_error(self) -> None:
        plain = self.tmp / "plain"
        plain.mkdir()
        with self.assertRaises(shared.ComparisonError):
            shared.accepted_digests(plain, CORPUS, 7, NOW)

    def test_a_missing_shared_file_is_an_error(self) -> None:
        self.repo.commit("v1", 1)
        (self.repo.path / CORPUS).unlink()
        status, output = self.check(("Danathar/appbox", "missing"))
        self.assertEqual(status, 2)
        self.assertIn("::error::cannot compare the copies", output)

    def test_a_malformed_line_is_an_error(self) -> None:
        self.repo.commit("v1", 1)
        out = io.StringIO()
        real = sys.stdout
        sys.stdout = out
        try:
            status = shared.main(["--root", str(self.repo.path)], stdin=io.StringIO("onlyonefield\n"), now=NOW)
        finally:
            sys.stdout = real
        self.assertEqual(status, 2)
        self.assertIn("onlyonefield", out.getvalue())

    def test_blank_lines_in_the_input_are_ignored(self) -> None:
        self.assertEqual(shared.parse_copies("\na b\n\n"), [("a", "b")])


class CommandLineTests(CaseBase):
    def test_the_script_runs_as_the_workflow_runs_it(self) -> None:
        current = self.repo.commit("v1", 1)
        stale = shared.sha256_hex(b"stale")
        base = [sys.executable, str(SCRIPT), "--root", str(self.repo.path), "--path", CORPUS, "--days", "7"]
        fresh = subprocess.run(base, input=f"Danathar/a {current}\n", capture_output=True, text=True)
        self.assertEqual((fresh.returncode, fresh.stdout), (0, ""))
        late = subprocess.run(base, input=f"Danathar/a {stale}\n", capture_output=True, text=True)
        self.assertEqual(late.returncode, 1)
        self.assertIn("::error::Danathar/a", late.stdout)


class NightlyStepTests(unittest.TestCase):
    def test_the_step_hands_the_corpus_comparison_to_the_script(self) -> None:
        body = step_run_body(NIGHTLY, STEP)
        self.assertIn("scripts/check_shared_copies.py", body)
        self.assertIn("--days 7", body)
        self.assertNotIn("want_corpus", body)

    def test_the_step_still_compares_the_shell_reader_exactly(self) -> None:
        body = step_run_body(NIGHTLY, STEP)
        self.assertIn("want_reader=$(raw Danathar/akmods", body)
        self.assertIn('check "Danathar/$repo" "$reader" "$want_reader"', body)

    def test_the_checkout_fetches_the_history_the_lookup_reads(self) -> None:
        self.assertEqual(step_with(NIGHTLY, "Checkout with full history").get("fetch-depth"), "0")

    def test_the_script_the_step_calls_exists(self) -> None:
        self.assertTrue(SCRIPT.is_file())


if __name__ == "__main__":
    unittest.main()
