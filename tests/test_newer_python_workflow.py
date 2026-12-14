"""Hold ci.yml's run of the unit suite on the Python versions users have.

The rest of the `test` job runs on 3.10, the oldest version the tool supports.
The Homebrew formula and the published image give users a newer one, so a
change in Python itself could break the tool for them with every check green.
The suite therefore runs again on 3.13, 3.14 and 3.15, inside the job the branch
ruleset requires.

The step's shell is executed against stand-in interpreters rather than
searched for version strings. setup-python leaves `python3` meaning the last
version listed, so a body that reads correctly can still hand both passes'
child processes the same interpreter, or skip a version and stay green.
"""

from __future__ import annotations

import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import _block_yaml  # noqa: E402
from _workflow_steps import step_run_body  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
CI_WORKFLOW = ROOT / ".github/workflows/ci.yml"
FORMULA = ROOT / "Formula/atomic-image-builder.rb"
SETUP_STEP = "Set up newer Python"
SUITE_STEP = "Check the unit suite on newer Python"
VERSIONS = ["3.13", "3.14", "3.15"]

# Records which version's directory the script was found in, the name it was
# started as, and its arguments.
STUB = """#!{bash}
printf '%s %s %s\\n' "{version}" "${{0##*/}}" "$*" >> "{log}"
exit {code}
"""


def _test_job_steps() -> dict[str, dict]:
    """The steps of the `test` job, the one the branch ruleset requires."""
    workflow = _block_yaml.parse(CI_WORKFLOW.read_text())
    return {step["name"]: step for step in workflow["jobs"]["test"]["steps"]}


class NewerPythonSetupTests(unittest.TestCase):
    def test_the_required_job_sets_up_each_newer_version(self) -> None:
        steps = _test_job_steps()
        self.assertIn(SETUP_STEP, steps)
        self.assertIn(SUITE_STEP, steps)
        self.assertEqual(steps[SETUP_STEP]["with"]["python-version"].split(), VERSIONS)

    def test_the_formula_python_is_one_of_them(self) -> None:
        match = re.search(r'depends_on "python@([0-9.]+)"', FORMULA.read_text())
        self.assertIsNotNone(match, "the formula no longer names its Python")
        self.assertIn(match.group(1), _test_job_steps()[SETUP_STEP]["with"]["python-version"].split())


class NewerPythonSuiteTests(unittest.TestCase):
    def run_step(self, installed: list[str], failing: str | None = None) -> tuple[int, list[str]]:
        bash = shutil.which("bash")
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / "calls"
            log.touch()
            path = []
            # Newest first, as setup-python leaves PATH: bare `python3` is the
            # last version it was given.
            for version in reversed(installed):
                bin_dir = Path(tmp) / version
                bin_dir.mkdir()
                for name in ("python3", f"python{version}"):
                    stub = bin_dir / name
                    stub.write_text(STUB.format(bash=bash, version=version, log=log, code=int(version == failing)))
                    stub.chmod(0o755)
                path.append(str(bin_dir))
            # Nothing else on PATH, so an interpreter installed on the machine
            # running this test cannot stand in for a missing one.
            proc = subprocess.run(
                [bash, "-e", "-c", step_run_body(CI_WORKFLOW, SUITE_STEP)],
                env={"PATH": ":".join(path)},
                cwd=tmp,
                capture_output=True,
                text=True,
            )
            return proc.returncode, log.read_text().splitlines()

    def test_each_version_runs_the_suite_with_python3_meaning_itself(self) -> None:
        code, calls = self.run_step(VERSIONS)
        self.assertEqual(code, 0)
        self.assertEqual(calls, [f"{version} python3 -m unittest discover -s tests" for version in VERSIONS])

    def test_a_failure_on_either_version_fails_the_step(self) -> None:
        for version in VERSIONS:
            with self.subTest(version=version):
                self.assertNotEqual(self.run_step(VERSIONS, failing=version)[0], 0)

    def test_a_missing_version_fails_the_step(self) -> None:
        for version in VERSIONS:
            with self.subTest(missing=version):
                code, _ = self.run_step([other for other in VERSIONS if other != version])
                self.assertNotEqual(code, 0)


if __name__ == "__main__":
    unittest.main()
