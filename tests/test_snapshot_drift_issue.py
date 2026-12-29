import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from maintenance_audit import SnapshotDrift, describe_pin_drift
from snapshot_drift_issue import (
    ISSUE_TITLE,
    PIN_ISSUE_TITLE,
    SUBPROCESS_TIMEOUT_SECONDS,
    DriftReport,
    collect_drift,
    collect_stale_pins,
    find_tracking_issue,
    main,
    render_body,
    render_pin_body,
    run_gh,
    sync,
    sync_pins,
    update_issue,
)

REPO_ROOT = Path(__file__).resolve().parents[1]


def gh_result(stdout: str = "", returncode: int = 0, stderr: str = "") -> subprocess.CompletedProcess:
    return subprocess.CompletedProcess(["gh"], returncode, stdout, stderr)


def issue_list(*issues: dict) -> str:
    return json.dumps(list(issues))


# The shape gh actually returns for this repository's own tracking issue (#226):
# its issue list is GraphQL-backed, so an app actor's login carries the "app/"
# prefix rather than the REST "[bot]" suffix. Spelled out here rather than
# imported from the module so a change to TRACKING_ISSUE_AUTHORS has to face a
# test that names the real value.
BOT_AUTHOR = {"is_bot": True, "login": "app/github-actions"}


class RunGhTests(unittest.TestCase):
    def test_run_gh_returns_stdout(self) -> None:
        with patch("snapshot_drift_issue.subprocess.run", return_value=gh_result("[]")) as run:
            self.assertEqual(run_gh(["issue", "list"]), "[]")
        self.assertEqual(run.call_args.args[0][:3], ["gh", "issue", "list"])

    def test_run_gh_raises_with_the_command_output(self) -> None:
        with patch("snapshot_drift_issue.subprocess.run", return_value=gh_result("", 1, "not authenticated")):
            with self.assertRaisesRegex(RuntimeError, "not authenticated"):
                run_gh(["issue", "list"])

    def test_run_gh_raises_when_gh_is_not_installed(self) -> None:
        with patch("snapshot_drift_issue.subprocess.run", side_effect=OSError("No such file")):
            with self.assertRaisesRegex(RuntimeError, "could not run gh"):
                run_gh(["issue", "list"])

    def test_run_gh_passes_a_timeout_and_converts_expiry(self) -> None:
        with patch("snapshot_drift_issue.subprocess.run") as run:
            run.side_effect = subprocess.TimeoutExpired(cmd=["gh", "issue", "list"], timeout=120)
            with self.assertRaisesRegex(RuntimeError, "timed out after 120s"):
                run_gh(["issue", "list"])
        self.assertEqual(run.call_args.kwargs["timeout"], SUBPROCESS_TIMEOUT_SECONDS)

    def test_run_gh_raises_even_when_the_command_said_nothing(self) -> None:
        with patch("snapshot_drift_issue.subprocess.run", return_value=gh_result("", 1, "")):
            with self.assertRaisesRegex(RuntimeError, "gh issue list failed"):
                run_gh(["issue", "list"])


class CollectDriftTests(unittest.TestCase):
    def test_collect_drift_reports_blocking_and_advisory_drift(self) -> None:
        # An issue tracking only the advisory would close itself at exactly the
        # point the drift got bad enough to fail the audit.
        with patch(
            "snapshot_drift_issue.check_upstream_drift",
            side_effect=[SnapshotDrift("far behind", True), SnapshotDrift("slightly behind", False)],
        ):
            report = collect_drift(REPO_ROOT)
        self.assertEqual(report, DriftReport(messages=["far behind", "slightly behind"]))

    def test_collect_drift_is_quiet_when_the_snapshots_match(self) -> None:
        with patch("snapshot_drift_issue.check_upstream_drift", return_value=None):
            self.assertEqual(collect_drift(REPO_ROOT), DriftReport())

    def test_collect_drift_marks_an_unloadable_source_unchecked(self) -> None:
        # A missing .template-source already fails the audit's local checks.
        # This script must not crash on top of that -- nor read a snapshot it
        # never compared as one that matches upstream.
        with tempfile.TemporaryDirectory() as tmp:
            with patch("snapshot_drift_issue.check_upstream_drift") as drift:
                report = collect_drift(Path(tmp))
            drift.assert_not_called()
        self.assertEqual(report.messages, [])
        self.assertEqual(len(report.unchecked), 2)
        self.assertTrue(all(reason.startswith("Could not load") for reason in report.unchecked))

    def test_collect_drift_keeps_an_unreachable_upstream_out_of_the_drift(self) -> None:
        # The audit's "Unable to query" advisory is not drift; filing it as
        # such opened the tracking issue on a network failure (#530).
        with patch(
            "snapshot_drift_issue.check_upstream_drift",
            side_effect=[RuntimeError("Could not resolve host: github.com"), SnapshotDrift("slightly behind", False)],
        ):
            report = collect_drift(REPO_ROOT)
        self.assertEqual(report.messages, ["slightly behind"])
        self.assertEqual(len(report.unchecked), 1)
        self.assertIn("Unable to query upstream template HEAD", report.unchecked[0])
        self.assertIn("Could not resolve host", report.unchecked[0])


    def test_collect_drift_keeps_an_uncounted_drift_out_of_the_drift(self) -> None:
        # HEAD moved but the compare call failed, so the message has no
        # commit count. Filed as drift it rewrote the issue body without the
        # count, and back again the next week, with upstream unchanged.
        with patch(
            "snapshot_drift_issue.check_upstream_drift",
            side_effect=[SnapshotDrift("behind, count unknown", False, counted=False), SnapshotDrift("slightly behind", False)],
        ):
            report = collect_drift(REPO_ROOT)
        self.assertEqual(report.messages, ["slightly behind"])
        self.assertEqual(len(report.unchecked), 1)
        self.assertIn("Unable to compare", report.unchecked[0])
        self.assertIn("behind, count unknown", report.unchecked[0])


class RenderBodyTests(unittest.TestCase):
    def test_render_body_lists_every_message(self) -> None:
        body = render_body(["snapshot a behind", "snapshot b behind"])
        self.assertIn("- snapshot a behind", body)
        self.assertIn("- snapshot b behind", body)
        self.assertIn("closes itself", body)
        self.assertNotIn("Last checked", body)

    def test_render_body_records_the_run_url_when_given(self) -> None:
        body = render_body(["drift"], run_url="https://example.test/run/1")
        self.assertIn("Last checked: https://example.test/run/1", body)


class FindTrackingIssueTests(unittest.TestCase):
    def test_find_tracking_issue_matches_on_exact_title(self) -> None:
        payload = issue_list(
            {"number": 3, "title": "something else", "body": "x", "author": BOT_AUTHOR},
            {"number": 7, "title": ISSUE_TITLE, "body": "current", "author": BOT_AUTHOR},
        )
        with patch("snapshot_drift_issue.run_gh", return_value=payload):
            self.assertEqual(find_tracking_issue(), (7, "current"))

    def test_find_tracking_issue_returns_none_when_absent(self) -> None:
        with patch("snapshot_drift_issue.run_gh", return_value=issue_list({"number": 3, "title": "other"})):
            self.assertIsNone(find_tracking_issue())

    def test_find_tracking_issue_ignores_a_title_somebody_else_wrote(self) -> None:
        # This repository is public, so the title on its own is squattable. An
        # adopted squat would take the weekly `issue edit`, the eventual
        # `issue close`, and -- the part that matters -- would make sync()'s
        # "no issue open" branch unreachable, so the real advisory would never
        # be filed again.
        payload = issue_list(
            {"number": 7, "title": ISSUE_TITLE, "body": "squatted", "author": {"is_bot": False, "login": "stranger"}},
        )
        with patch("snapshot_drift_issue.run_gh", return_value=payload):
            self.assertIsNone(find_tracking_issue())

    def test_find_tracking_issue_skips_a_squat_and_keeps_looking(self) -> None:
        # Order is not guaranteed, and a squatted issue filed first must not
        # hide the genuine one behind it.
        payload = issue_list(
            {"number": 7, "title": ISSUE_TITLE, "body": "squatted", "author": {"login": "stranger"}},
            {"number": 9, "title": ISSUE_TITLE, "body": "genuine", "author": BOT_AUTHOR},
        )
        with patch("snapshot_drift_issue.run_gh", return_value=payload):
            self.assertEqual(find_tracking_issue(), (9, "genuine"))

    def test_find_tracking_issue_accepts_the_rest_spelling_of_the_bot(self) -> None:
        # gh's issue list uses GraphQL, but an issue read back through the REST
        # shape spells the same actor "github-actions[bot]". Both are this
        # workflow's own identity.
        payload = issue_list({"number": 7, "title": ISSUE_TITLE, "body": "b", "author": {"login": "github-actions[bot]"}})
        with patch("snapshot_drift_issue.run_gh", return_value=payload):
            self.assertEqual(find_tracking_issue(), (7, "b"))

    def test_find_tracking_issue_rejects_an_unusable_author_field(self) -> None:
        # An absent or wrongly-shaped author has to read as "somebody else".
        # Reading it as "no objection" is exactly the title-only match this
        # check replaced.
        for author in (None, "app/github-actions", {}, {"login": None}, {"is_bot": True}):
            with self.subTest(author=author):
                payload = issue_list({"number": 7, "title": ISSUE_TITLE, "body": "b", "author": author})
                with patch("snapshot_drift_issue.run_gh", return_value=payload):
                    self.assertIsNone(find_tracking_issue())

    def test_find_tracking_issue_asks_gh_for_the_author(self) -> None:
        # Without the field in the request every issue comes back authorless,
        # and the check above would silently reject the genuine tracking issue
        # forever -- filing a duplicate every week instead of none.
        with patch("snapshot_drift_issue.run_gh", return_value="[]") as gh:
            find_tracking_issue()
        args = gh.call_args.args[0]
        self.assertIn("author", args[args.index("--json") + 1].split(","))

    def test_find_tracking_issue_tolerates_junk_entries_and_empty_output(self) -> None:
        payload = issue_list({"number": "not-an-int", "title": ISSUE_TITLE, "author": BOT_AUTHOR})
        with patch("snapshot_drift_issue.run_gh", return_value=payload):
            self.assertIsNone(find_tracking_issue())
        with patch("snapshot_drift_issue.run_gh", return_value=""):
            self.assertIsNone(find_tracking_issue())

    def test_find_tracking_issue_defaults_a_missing_body(self) -> None:
        with patch(
            "snapshot_drift_issue.run_gh",
            return_value=issue_list({"number": 7, "title": ISSUE_TITLE, "author": BOT_AUTHOR}),
        ):
            self.assertEqual(find_tracking_issue(), (7, ""))

    def test_find_tracking_issue_rejects_non_json_output(self) -> None:
        # gh can exit 0 and print something that is not JSON -- an auth notice,
        # an upgrade warning. That has to become a RuntimeError, because it is
        # the only thing main() catches; anything else fails the weekly audit.
        with patch("snapshot_drift_issue.run_gh", return_value="gh: upgrade available"):
            with self.assertRaisesRegex(RuntimeError, "Invalid JSON from gh issue list"):
                find_tracking_issue()

    def test_find_tracking_issue_rejects_a_non_list_payload(self) -> None:
        with patch("snapshot_drift_issue.run_gh", return_value='{"number": 1}'):
            with self.assertRaisesRegex(RuntimeError, "Unexpected issue list payload"):
                find_tracking_issue()

    def test_find_tracking_issue_passes_the_repo_through(self) -> None:
        with patch("snapshot_drift_issue.run_gh", return_value="[]") as gh:
            find_tracking_issue("owner/name")
        self.assertIn("--repo", gh.call_args.args[0])
        self.assertIn("owner/name", gh.call_args.args[0])


class SyncTests(unittest.TestCase):
    def test_sync_opens_an_issue_when_drift_appears(self) -> None:
        with patch("snapshot_drift_issue.collect_drift", return_value=DriftReport(messages=["snapshot behind"])):
            with patch("snapshot_drift_issue.find_tracking_issue", return_value=None):
                with patch("snapshot_drift_issue.run_gh", return_value="https://example.test/issues/9\n") as gh:
                    message = sync(REPO_ROOT)
        self.assertIn("https://example.test/issues/9", message)
        self.assertIn("issue", gh.call_args.args[0])
        self.assertIn("create", gh.call_args.args[0])

    def test_sync_updates_the_existing_issue_when_the_drift_changed(self) -> None:
        with patch("snapshot_drift_issue.collect_drift", return_value=DriftReport(messages=["now 30 commits behind"])):
            with patch("snapshot_drift_issue.find_tracking_issue", return_value=(9, "stale body")):
                with patch("snapshot_drift_issue.run_gh", return_value="") as gh:
                    message = sync(REPO_ROOT)
        self.assertIn("updated #9", message)
        self.assertIn("edit", gh.call_args.args[0])

    def test_sync_leaves_an_unchanged_issue_alone(self) -> None:
        # A weekly edit with identical content is the same noise this exists to
        # avoid, one inbox over.
        body = render_body(["unchanged drift"], run_url="https://example.test/run/1")
        with patch("snapshot_drift_issue.collect_drift", return_value=DriftReport(messages=["unchanged drift"])):
            with patch("snapshot_drift_issue.find_tracking_issue", return_value=(9, body)):
                with patch("snapshot_drift_issue.run_gh") as gh:
                    message = sync(REPO_ROOT, run_url="https://example.test/run/2")
        gh.assert_not_called()
        self.assertIn("unchanged", message)

    def test_sync_closes_the_issue_once_the_drift_clears(self) -> None:
        with patch("snapshot_drift_issue.collect_drift", return_value=DriftReport()):
            with patch("snapshot_drift_issue.find_tracking_issue", return_value=(9, "body")):
                with patch("snapshot_drift_issue.run_gh", return_value="") as gh:
                    message = sync(REPO_ROOT)
        self.assertIn("closed #9", message)
        commands = [call.args[0] for call in gh.call_args_list]
        self.assertIn("comment", commands[0])
        self.assertIn("close", commands[1])

    def test_sync_does_nothing_when_clean_and_no_issue_is_open(self) -> None:
        with patch("snapshot_drift_issue.collect_drift", return_value=DriftReport()):
            with patch("snapshot_drift_issue.find_tracking_issue", return_value=None):
                with patch("snapshot_drift_issue.run_gh") as gh:
                    message = sync(REPO_ROOT)
        gh.assert_not_called()
        self.assertIn("nothing to do", message)

    def test_sync_passes_the_repo_through_to_every_write(self) -> None:
        with patch("snapshot_drift_issue.collect_drift", return_value=DriftReport()):
            with patch("snapshot_drift_issue.find_tracking_issue", return_value=(9, "body")):
                with patch("snapshot_drift_issue.run_gh", return_value="") as gh:
                    sync(REPO_ROOT, repo="owner/name")
        for call in gh.call_args_list:
            self.assertIn("--repo", call.args[0])

    def test_sync_does_not_open_an_issue_when_upstream_is_unreachable(self) -> None:
        # #530: the audit's "Unable to query" advisory used to be filed as
        # drift, so a run that could not reach GitHub opened the tracking issue
        # with nothing in it but ls-remote errors -- and the next clean run
        # closed it again. Exercised at the git boundary, not collect_drift.
        unreachable = subprocess.CompletedProcess(
            ["git"], 128, "", "fatal: unable to access: Could not resolve host: github.com"
        )
        with patch("maintenance_audit.subprocess.run", return_value=unreachable):
            with patch("snapshot_drift_issue.run_gh") as gh:
                message = sync(REPO_ROOT)
        gh.assert_not_called()
        self.assertIn("left the tracking issue as it is", message)
        self.assertIn("Could not resolve host", message)

    def test_sync_does_not_close_the_issue_when_no_source_was_compared(self) -> None:
        # #530: with every .template-source unloadable there was nothing to
        # report, which read as "in sync" and closed an open issue on the
        # strength of a comparison that never happened.
        with tempfile.TemporaryDirectory() as tmp:
            with patch("snapshot_drift_issue.find_tracking_issue", return_value=(9, "body")):
                with patch("snapshot_drift_issue.run_gh") as gh:
                    message = sync(Path(tmp))
        gh.assert_not_called()
        self.assertIn("left the tracking issue as it is", message)
        self.assertIn("Could not load", message)

    def test_sync_does_not_rewrite_the_issue_from_a_partial_comparison(self) -> None:
        # One snapshot compared and drifted, the other unchecked. Rewriting the
        # body from that subset drops the unchecked snapshot's line, and the
        # next complete run puts it back: two edits for nothing having moved.
        report = DriftReport(messages=["snapshot behind"], unchecked=["Unable to query upstream template HEAD"])
        with patch("snapshot_drift_issue.collect_drift", return_value=report):
            with patch("snapshot_drift_issue.find_tracking_issue", return_value=(9, "older body")):
                with patch("snapshot_drift_issue.run_gh") as gh:
                    sync(REPO_ROOT)
        gh.assert_not_called()


class StalePinTests(unittest.TestCase):
    """The pin advisories, filed the way snapshot drift is."""

    def pins(self, *advisories: str):
        return patch("snapshot_drift_issue.audit_shipped_pins", return_value=list(advisories))

    def test_a_stale_pin_opens_its_own_issue(self) -> None:
        # An open snapshot issue must not be taken for the pin issue.
        listed = issue_list({"number": 3, "title": ISSUE_TITLE, "body": "drift", "author": BOT_AUTHOR})
        with self.pins("sigstore/cosign has released v9"):
            with patch("snapshot_drift_issue.run_gh", side_effect=[listed, "https://example.test/issues/9\n"]) as gh:
                message = sync_pins(run_url="https://example.test/run/1")
        self.assertIn("https://example.test/issues/9", message)
        create = gh.call_args.args[0]
        self.assertEqual(create[:2], ["issue", "create"])
        self.assertEqual(create[create.index("--title") + 1], PIN_ISSUE_TITLE)
        body = create[create.index("--body") + 1]
        self.assertIn("- sigstore/cosign has released v9", body)
        self.assertIn("Last checked: https://example.test/run/1", body)

    def test_the_body_leaves_out_the_run_when_there_is_none(self) -> None:
        self.assertNotIn("Last checked", render_pin_body(["stale"]))

    def test_an_unchanged_list_leaves_the_issue_alone(self) -> None:
        body = render_pin_body(["stale"], run_url="https://example.test/run/1")
        listed = issue_list({"number": 9, "title": PIN_ISSUE_TITLE, "body": body, "author": BOT_AUTHOR})
        with self.pins("stale"), patch("snapshot_drift_issue.run_gh", return_value=listed) as gh:
            message = sync_pins(run_url="https://example.test/run/2")
        self.assertEqual(gh.call_count, 1)
        self.assertIn("left #9 as it is", message)

    def test_the_issue_closes_once_every_pin_is_current(self) -> None:
        listed = issue_list({"number": 9, "title": PIN_ISSUE_TITLE, "body": "b", "author": BOT_AUTHOR})
        with self.pins(), patch("snapshot_drift_issue.run_gh", return_value=listed) as gh:
            message = sync_pins(repo="owner/name")
        self.assertIn("closed #9", message)
        self.assertEqual([call.args[0][:2] for call in gh.call_args_list[1:]], [["issue", "comment"], ["issue", "close"]])

    def test_a_pin_ahead_of_its_tag_is_not_tracked(self) -> None:
        # Real: upstream moved ublue-os/remove-unwanted-software's v8 back 26
        # commits. The advice is to leave the pin, so an issue listing it
        # could never close.
        for comparison, tracked in ((("behind", 0, 26), 0), (("ahead", 6, 0), 1), (("diverged", 2, 3), 1)):
            with self.subTest(comparison=comparison):
                with patch("maintenance_audit.query_github_comparison", return_value=comparison):
                    advisory = describe_pin_drift("owner/action", "v8", "a" * 40, "b" * 40)
                with self.pins(advisory):
                    report = collect_stale_pins()
                self.assertEqual(len(report.messages), tracked)
                self.assertEqual(report.unchecked, [])

    def test_a_downgrade_does_not_hide_the_pins_listed_after_it(self) -> None:
        # The skipped advisory comes first, so stopping there would read as
        # every pin being current and close the issue.
        with patch("maintenance_audit.query_github_comparison", return_value=("behind", 0, 26)):
            downgrade = describe_pin_drift("owner/action", "v8", "a" * 40, "b" * 40)
        with self.pins(downgrade, "stale"):
            report = collect_stale_pins()
        self.assertEqual(report, DriftReport(messages=["stale"]))

    def test_the_run_url_cannot_be_passed_by_position(self) -> None:
        with self.assertRaises(TypeError):
            render_pin_body(["stale"], "https://example.test/run/1")

    def test_the_issue_settings_cannot_be_passed_by_position(self) -> None:
        # Three of them are adjacent strings, so a positional call could swap
        # them without any error. The unchecked report keeps gh out of it.
        report = DriftReport(unchecked=["rate limited"])
        with self.assertRaises(TypeError):
            update_issue(report, "title", "subject", "compared", "cleared", render_pin_body, None, None)

    def test_a_pin_that_could_not_be_compared_is_unchecked(self) -> None:
        with patch("maintenance_audit.query_github_comparison", side_effect=RuntimeError("rate limited")):
            advisory = describe_pin_drift("owner/action", "v8", "a" * 40, "b" * 40)
        with self.pins("stale", advisory), patch("snapshot_drift_issue.run_gh") as gh:
            message = sync_pins()
        gh.assert_not_called()
        self.assertIn("left the tracking issue as it is", message)

    def test_every_check_that_cannot_reach_upstream_is_unchecked(self) -> None:
        # Driven through the real checks: one that worded its failure another
        # way would be filed as a stale pin on a network error.
        with patch("urllib.request.urlopen", side_effect=TimeoutError("timed out")):
            report = collect_stale_pins()
        self.assertEqual(report.messages, [])
        self.assertTrue(report.unchecked)


class MainTests(unittest.TestCase):
    def test_main_prints_the_outcome(self) -> None:
        with patch("snapshot_drift_issue.sync", return_value="did a thing") as synced:
            with patch("snapshot_drift_issue.sync_pins", return_value="did another") as pins:
                with patch("builtins.print") as printed:
                    self.assertEqual(main(["--repo-root", str(REPO_ROOT), "--run-url", "u"]), 0)
        self.assertEqual([call.args for call in printed.call_args_list], [("did a thing",), ("did another",)])
        self.assertEqual(synced.call_args.kwargs["run_url"], "u")
        self.assertEqual(pins.call_args.kwargs["run_url"], "u")

    def test_main_never_fails_the_audit_over_issue_bookkeeping(self) -> None:
        # The audit's own exit code is the signal. A GitHub hiccup here must
        # not turn a green audit red, which would recreate the problem #129
        # was filed about.
        # Trouble with the first issue must not skip the second either.
        with patch("snapshot_drift_issue.sync", side_effect=RuntimeError("gh exploded")):
            with patch("snapshot_drift_issue.sync_pins", side_effect=RuntimeError("gh broke again")):
                with patch("builtins.print") as printed:
                    self.assertEqual(main([]), 0)
        self.assertEqual(
            [call.args[0] for call in printed.call_args_list],
            ["Could not sync the snapshot drift issue: gh exploded", "Could not sync the stale pin issue: gh broke again"],
        )


if __name__ == "__main__":
    unittest.main()
