"""Pin the run-cancelling policy of .github/workflows/ci.yml.

A newer push to a branch or pull request cancels the run for the older commit.
Runs on `main` are the exception: each one gets a group of its own, because a
shared group would cancel a running run, and even with `cancel-in-progress`
off GitHub would still drop a queued one.
"""

import unittest
from pathlib import Path

from _block_yaml import parse

CI_WORKFLOW = Path(__file__).resolve().parents[1] / ".github/workflows/ci.yml"


def top_level_block(text: str, key: str) -> str:
    """The lines of one column-zero mapping entry, up to the next one."""
    lines = text.splitlines()
    start = lines.index(f"{key}:")
    block = [lines[start]]
    for line in lines[start + 1 :]:
        if line and not line.startswith((" ", "#")):
            break
        block.append(line)
    return "\n".join(block)


class CiConcurrencyTests(unittest.TestCase):
    def test_superseded_runs_are_cancelled_except_on_main(self) -> None:
        block = top_level_block(CI_WORKFLOW.read_text(encoding="utf-8"), "concurrency")

        self.assertEqual(
            parse(block),
            {
                "concurrency": {
                    "group": (
                        "ci-${{ github.event_name }}-"
                        "${{ github.ref == 'refs/heads/main' && github.run_id || github.ref }}"
                    ),
                    "cancel-in-progress": True,
                }
            },
        )


if __name__ == "__main__":
    unittest.main()
