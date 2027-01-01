"""Every workflow patcher must read a workflow however its YAML is spelled.

`uses:`, `"uses":` and `uses :` are one key to YAML and to GitHub Actions, and
so is a key with a comment behind it. A patcher that compares the text of a line
skips the other spellings and reports nothing, and that kept being found one
patcher at a time (#525, #698, #1096). These tests respell every line of each
bundled workflow and require the same patched result, so a new patcher, or a
new line in a snapshot, is covered without adding a case here.
"""

from __future__ import annotations

import re
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from atomic_image_builder import App, block_scalar_body_indexes  # noqa: E402

SNAPSHOTS = ROOT / "template_snapshots"
LINE_RE = re.compile(r"""^(?P<lead>\s*(?:- )?)(?P<quote>["']?)(?P<key>[A-Za-z_][\w.-]*)(?P=quote)\s*:(?P<value>\s.*)?$""")
# Keys whose value is a string, so that quoting it changes nothing. Quoting
# `true` would turn it into another type.
STRING_KEYS = {"uses", "if", "runs-on", "cron"}
NOTE = " # a note"


def noted(value: str) -> str:
    """`value` with a comment behind it, unless it has one or opens a script."""
    return value if "#" in value or value.strip()[:1] in ("|", ">") else value + NOTE


def quoted_value(key: str, value: str) -> str:
    text = value.strip()
    if key not in STRING_KEYS or not text or text[0] in "\"'":
        return value
    text, hash_sign, comment = text.partition(" #")
    return f' "{text}"{hash_sign}{comment}'


SPELLINGS = {
    "double-quoted key": lambda key, value: f'"{key}":{value}',
    "single-quoted key": lambda key, value: f"'{key}':{value}",
    "space before the colon": lambda key, value: f"{key} :{value}",
    "comment at the end": lambda key, value: f"{key}:{noted(value)}",
    "quoted value": lambda key, value: f"{key}:{quoted_value(key, value)}",
}


def rewrite_keys(text: str, spell) -> str:
    """`text` with `spell` applied to every key that is not inside a script."""
    lines = text.splitlines()
    scripts = block_scalar_body_indexes(lines)
    for index, line in enumerate(lines):
        match = LINE_RE.match(line)
        if match is None or index in scripts:
            continue
        lines[index] = match["lead"] + spell(match["key"], match["value"] or "")
    return "\n".join(lines) + "\n"


def plain(text: str) -> str:
    """`text` with every spelling above undone."""

    def spell(key: str, value: str) -> str:
        value = value.replace(NOTE, "").strip()
        value = re.sub(r"""^(["'])(.*?)\1(?=\s+#|$)""", r"\2", value)
        return f"{key}: {value}".rstrip()

    return rewrite_keys(text, spell)


class WorkflowSpellingTests(unittest.TestCase):
    def patchers(self):
        app = App()
        return {
            "containerfile/.github/workflows/build.yml": app.patch_container_workflow,
            "containerfile/.github/workflows/build-disk.yml": app.patch_container_disk_workflow,
            "bluebuild/.github/workflows/build.yml": app.patch_bluebuild_workflow,
        }

    def test_every_bundled_workflow_is_covered(self) -> None:
        bundled = {path.relative_to(SNAPSHOTS).as_posix() for path in SNAPSHOTS.glob("*/.github/workflows/*.y*ml")}
        self.assertEqual(bundled, set(self.patchers()))

    def test_a_respelled_workflow_gets_the_same_patches(self) -> None:
        for name, patch in self.patchers().items():
            original = (SNAPSHOTS / name).read_text()
            expected = plain(patch(original))
            for spelling, spell in SPELLINGS.items():
                with self.subTest(workflow=name, spelling=spelling):
                    respelled = rewrite_keys(original, spell)
                    self.assertNotEqual(respelled, original)
                    self.assertEqual(plain(respelled), plain(original))
                    self.assertEqual(plain(patch(respelled)), expected)

    def test_a_respelled_image_description_is_replaced(self) -> None:
        # The bundled workflow no longer carries IMAGE_DESC, so the test above
        # does not reach the line that repositories made from older ones have.
        app = App()
        app.config.image_desc = "The new description"
        for key in ("IMAGE_DESC:", '"IMAGE_DESC":', "'IMAGE_DESC':", "IMAGE_DESC :"):
            with self.subTest(key=key):
                patched = app.patch_container_workflow(f"env:\n  {key} The old one\n")
                self.assertEqual(patched.count("IMAGE_DESC"), 1)
                self.assertIn("The new description", patched)
                self.assertNotIn("The old one", patched)


if __name__ == "__main__":
    unittest.main()
