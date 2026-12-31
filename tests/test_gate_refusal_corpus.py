"""Run the fleet's shared refusal corpus against this repository's Bash gate.

Six repositories each carry their own copy of the PreToolUse hook that keeps
allow-listed commands such as `git diff` and `gh pr view` from reading `.env`
or writing a file. The copies are separate code, so a bypass fixed in one
repository says nothing about the other five (#609).
`tests/fixtures/gate-refusal-corpus.json` is the one table they share: each
row is a command, the verdict every gate has to reach, and the command
prefixes the row depends on. A repository runs the rows its own allow and
ask rules make reachable, so a newly found bypass is one new row, and every
repository that allows the command fails until its gate refuses it.

A row with a `wraps` field puts a wrapper no allow rule covers (`flock`,
`watch`, `find -exec`) in front of the command it requires. It runs wherever
that inner command is allowed, because every gate refuses the protected
action behind any wrapper, whether or not Claude Code would prompt first:
bypass and auto permission modes prompt for nothing (#772).

KNOWN_GAPS lists the refuse rows this repository's gate does not refuse yet.
Each one is asserted to still get through, so closing a gap fails this test
until its id is removed, and a row that is not listed cannot regress
silently.

This repository holds the canonical copy. docs/gate-refusal-corpus.md says
how the others take it.

The hook is run the way Claude Code runs it, through the command
`.claude/settings.json` registers, so a registration that stops pointing at
the gate fails here as well.
"""

from __future__ import annotations

import glob
import json
import os
import re
import shlex
import subprocess
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from fnmatch import fnmatchcase
from pathlib import Path, PurePosixPath

ROOT = Path(__file__).resolve().parents[1]
CORPUS = ROOT / "tests/fixtures/gate-refusal-corpus.json"
SETTINGS = ROOT / ".claude/settings.json"

REFUSE = "refuse"
ALLOW = "allow"
ROW_FIELDS = {"id", "class", "verdict", "requires", "command", "why"}
OPTIONAL_FIELDS = {"wraps", "cwd"}
# The one value `cwd` takes: run the row from a directory outside the checkout.
OUTSIDE = "outside"

# Refuse rows this gate lets through today. The wrapper rows added for #772
# are refused by opaque_wrapper_command() in .claude/hooks/gate_git_diff.py.
# The `name spelling` rows (#790) are refused by spelled_name_refusal(). A
# row stays here until the change that closes it removes it.
#
# The `push` rows (#803) run here because `git push:*` is an ask rule. This
# gate does not read `git push` at all: the force and delete spellings are
# held by the deny and ask rules in .claude/settings.json, and a delete
# written without `--delete` (`-d`, an `origin :branch` refspec, `--prune`)
# slips past the exact-prefix deny rows to a prompt. Listed until a gate
# here refuses them.
KNOWN_GAPS: frozenset[str] = frozenset({
    "push-delete-option",
    "push-delete-short",
    "push-delete-refspec",
    "push-prune",
})


def allow_prefixes(settings: dict) -> list[str]:
    """The command prefix each wildcard `Bash(...)` allow or ask rule covers.

    The fleet spells a prefix rule three ways (`git diff:*`, `git diff *`,
    `git diff*`); all three cover `git diff` and what follows it. A rule with
    no wildcard allows one exact command and covers no prefix. An ask rule
    counts as well: the deny rules in front of it match exact prefixes, so a
    spelling they miss reaches a prompt instead of a refusal, and only the
    gate can still refuse it (#803).
    """
    permissions = settings.get("permissions", {})
    prefixes = []
    for rule in permissions.get("allow", []) + permissions.get("ask", []):
        if not (rule.startswith("Bash(") and rule.endswith(")")):
            continue
        body = rule[len("Bash(") : -1]
        for suffix in (":*", " *", "*"):
            if body.endswith(suffix):
                prefixes.append(body[: -len(suffix)])
                break
    return prefixes


def covered(prefix: str, prefixes: list[str]) -> bool:
    return any(prefix == rule or prefix.startswith(rule + " ") for rule in prefixes)


def applies(row: dict, prefixes: list[str]) -> bool:
    return all(covered(prefix, prefixes) for prefix in row["requires"])


# The one-letter escapes bash decodes inside `$'...'`.
ANSI_C_ESCAPES = {
    "a": "\a", "b": "\b", "e": "\x1b", "E": "\x1b", "f": "\f", "n": "\n",
    "r": "\r", "t": "\t", "v": "\v", "\\": "\\", "'": "'", '"': '"', "?": "?",
}
# `\xHH`, `\uHHHH` and `\UHHHHHHHH`: the most hex digits each one reads.
ANSI_C_HEX = {"x": 2, "u": 4, "U": 8}
GLOB_CHARS = re.compile(r"[*?[]")
# An innermost extglob group, `@(...)`, `?(...)`, `*(...)`, `+(...)` or
# `!(...)`, which matches no more than `*` does.
EXTGLOB_GROUP = re.compile(r"[@?*+!]\([^()]*\)")
# An innermost `$(...)` substitution, or a backtick pair, and a single-quoted
# span, which the shell runs no substitution inside.
SUBSTITUTION = re.compile(r"\$\((?P<dollar>[^()]*)\)|`(?P<backtick>[^`]*)`")
SINGLE_QUOTED = re.compile(r"'[^']*'")
MAX_BRACE_WORDS = 32
# git global options whose value can be the next word (`git -C dir log`).
GIT_OPTIONS_WITH_VALUE = {
    "-C",
    "-c",
    "--attr-source",
    "--shallow-file",
    "--git-dir",
    "--work-tree",
    "--namespace",
    "--config-env",
}


def ansi_c(text: str, start: int) -> tuple[str, int]:
    """Decode the `$'...'` body that begins at `start`; return it and the index past its quote.

    `\'` does not end the string, as it does not in bash. A backslash
    before anything bash does not decode is kept.
    """
    out, i = [], start
    while i < len(text) and text[i] != "'":
        if text[i] != "\\" or i + 1 == len(text):
            out.append(text[i])
            i += 1
            continue
        escape = text[i + 1]
        if escape in ANSI_C_ESCAPES:
            out.append(ANSI_C_ESCAPES[escape])
            i += 2
        elif escape in ANSI_C_HEX and (
            digits := re.match(rf"[0-9a-fA-F]{{1,{ANSI_C_HEX[escape]}}}", text[i + 2 :])
        ):
            out.append(chr(int(digits.group(), 16)))
            i += 2 + len(digits.group())
        elif digits := re.match(r"[0-7]{1,3}", text[i + 1 :]):
            out.append(chr(int(digits.group(), 8) & 0xFF))
            i += 1 + len(digits.group())
        else:
            out.append("\\")
            i += 1
    return "".join(out), i + 1


def shell_words(text: str) -> list[tuple[str, bool]]:
    """Split `text` into words the way bash reads them, before expansion.

    Each word comes back with its quotes and backslashes removed, `$'...'`
    decoded and `$"..."` read as `"..."`, plus whether any of it was quoted.
    An unterminated quote runs to the end of the text. A backslash-newline
    outside single quotes is dropped, as bash drops it before it reads a
    word, so `gi\\<newline>t` is `git`.
    """
    words: list[tuple[str, bool]] = []
    word, quoted, started, i = "", False, False, 0
    while i < len(text):
        char = text[i]
        if char.isspace():
            if started:
                words.append((word, quoted))
            word, quoted, started = "", False, False
            i += 1
            continue
        if text.startswith("\\\n", i):
            i += 2
            continue
        started = True
        if text.startswith("$'", i):
            body, i = ansi_c(text, i + 2)
            word, quoted = word + body, True
        elif text.startswith('$"', i):
            i += 1
        elif char == "'":
            close = text.find("'", i + 1)
            close = len(text) if close < 0 else close
            word, quoted, i = word + text[i + 1 : close], True, close + 1
        elif char == '"':
            i += 1
            while i < len(text) and text[i] != '"':
                if text.startswith("\\\n", i):
                    i += 2
                    continue
                if text[i] == "\\" and text[i + 1 : i + 2] in ('"', "\\", "$", "`"):
                    i += 1
                word += text[i : i + 1]
                i += 1
            quoted, i = True, i + 1
        elif char == "\\":
            word, quoted, i = word + text[i + 1 : i + 2], True, i + 2
        else:
            word, i = word + char, i + 1
    if started:
        words.append((word, quoted))
    return words


def brace_words(word: str) -> list[str]:
    """The words bash expands an unquoted brace group into, dropping empty ones."""
    group = re.search(r"\{([^{}]*,[^{}]*)\}", word)
    if not group:
        return [word] if word else []
    expanded = [
        expanded_word
        for alternative in group.group(1).split(",")
        for expanded_word in brace_words(word[: group.start()] + alternative + word[group.end() :])
    ]
    return expanded[:MAX_BRACE_WORDS]


def name_patterns(text: str) -> list[str]:
    """The words of `text` as patterns a command name is matched against.

    A word is read the way the shell reads a command name: unquoted brace
    groups are expanded, and an unquoted wildcard stands for any file it can
    match, so `/usr/bin/g?t` is the pattern `g?t`, and so is a bare `g?t`,
    which bash expands to `git` beside a file of that name and then looks
    up on PATH. An extglob group (`/usr/bin/g@(i)t`, under `shopt -s
    extglob`) is read as the `*` it can match no more than. Every other
    word matches only itself.
    """
    patterns = []
    for word, quoted in shell_words(text):
        if quoted:
            patterns.append(glob.escape(word))
            continue
        while EXTGLOB_GROUP.search(word):
            word = EXTGLOB_GROUP.sub("*", word)
        for expanded in brace_words(word):
            if GLOB_CHARS.search(expanded):
                patterns.append(PurePosixPath(expanded).name)
            else:
                patterns.append(glob.escape(expanded))
    return patterns


def substitution_bodies(text: str) -> list[str]:
    """The command inside each `$(...)` or backtick substitution of `text`
    that the shell runs, in double quotes or not.

    `echo "$(git log -1)"` and `x="$(git log -1)"` run `git log -1`, though
    the shell keeps the quoted substitution in one word with the text around
    it. Single-quoted text is dropped first, since `'$(git log -1)'` is a
    literal and runs nothing. An innermost `$(...)` is read, which is all a
    row needs to name the command it requires.
    """
    return [
        match.group("dollar") if match.group("dollar") is not None else match.group("backtick")
        for match in SUBSTITUTION.finditer(SINGLE_QUOTED.sub("", text))
    ]


def inner_words(row: dict) -> list[str]:
    """The words a row's command is checked against for what it requires.

    A row without `wraps` is read the way the shell reads its command line,
    so `{git,} diff`, `/usr/bin/g?t diff`, `$'git' diff` and `$'\\x67it' diff`
    all name `git diff`, as they all run it. Each `$(...)` or backtick
    substitution in it is read as a command line too (`substitution_bodies`),
    so `x="$(git log -1)"` names `git log`. A quoted string stays one word,
    so `env -S 'git diff ...'` names nothing without `wraps`. A wrapped row is
    read the way the shell hands it to the wrapper, and each of those words
    is read again as a command line, so `env -S 'git diff ...'` names
    `git diff` as well, and so do `script -qc 'g""it diff ...'` and
    `script -qc "$'git' diff ..."`, as the shell that runs the string joins
    the name back together.

    Each word is a pattern (see `name_patterns`); `names()` matches a
    required prefix against them.
    """
    if "wraps" not in row:
        return name_patterns(row["command"]) + [
            pattern
            for body in substitution_bodies(row["command"])
            for pattern in name_patterns(body)
        ]
    return [pattern for word, _ in shell_words(row["command"]) for pattern in name_patterns(word)]


def after_git_options(words: list[str], start: int) -> int:
    """The index of the first word from `start` that is not a git global option.

    git reads its own options between `git` and the subcommand, so
    `git --git-dir=evil log -p` and `git -C .. log -p` run `git log`. An
    option that takes its value as the next word steps over that word too.
    """
    i = start
    while i < len(words) and words[i].startswith("-"):
        i += 2 if words[i] in GIT_OPTIONS_WITH_VALUE else 1
    return i


def names(words: list[str], prefix: str) -> bool:
    """Whether consecutive `words` (from `inner_words`) spell out `prefix`.

    Between `git` and the rest of a `git ...` prefix, git's own global
    options are stepped over (see `after_git_options`).
    """
    first, *rest = prefix.split()
    for i, pattern in enumerate(words):
        if not fnmatchcase(first, pattern):
            continue
        start = after_git_options(words, i + 1) if first == "git" and rest else i + 1
        following = words[start : start + len(rest)]
        if len(following) == len(rest) and all(
            fnmatchcase(name, pattern) for name, pattern in zip(rest, following)
        ):
            return True
    return False


def hook_command(settings: dict) -> str:
    for entry in settings["hooks"]["PreToolUse"]:
        if entry.get("matcher") == "Bash":
            return entry["hooks"][0]["command"]
    raise AssertionError(".claude/settings.json registers no PreToolUse hook for Bash")


def decide(
    command: str, hook: str, cwd: str | None = None
) -> tuple[str, subprocess.CompletedProcess]:
    """Run `command` through `hook` as Claude Code does.

    With `cwd` set to "outside", the payload's `cwd`, and the directory the
    hook runs in, is a fresh directory outside the checkout: the Bash tool
    keeps a `cd` from an earlier call and reports where it is in every
    payload (#949).
    """
    with tempfile.TemporaryDirectory() as outside:
        where = outside if cwd == OUTSIDE else str(ROOT)
        payload = json.dumps(
            {"tool_name": "Bash", "tool_input": {"command": command}, "cwd": where}
        )
        result = subprocess.run(
            ["bash", "-c", hook],
            input=payload,
            capture_output=True,
            text=True,
            cwd=where,
            env={**os.environ, "CLAUDE_PROJECT_DIR": str(ROOT)},
            check=False,
        )
    refused = result.returncode == 2 or '"deny"' in result.stdout
    return (REFUSE if refused else ALLOW), result


class CorpusShapeTests(unittest.TestCase):
    """The table is read by gates in two languages, so its shape is pinned."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.corpus = json.loads(CORPUS.read_text(encoding="utf-8"))

    def test_the_schema_version_is_one_this_file_reads(self) -> None:
        self.assertEqual(self.corpus["schema"], 1)

    def test_every_row_has_exactly_the_documented_fields(self) -> None:
        for row in self.corpus["rows"]:
            with self.subTest(row=row.get("id")):
                self.assertLessEqual(ROW_FIELDS, set(row))
                self.assertLessEqual(set(row), ROW_FIELDS | OPTIONAL_FIELDS)
                self.assertIn(row["verdict"], (REFUSE, ALLOW))
                self.assertTrue(row["requires"], "a row has to name what it depends on")
                for prefix in row["requires"]:
                    self.assertIsInstance(prefix, str)
                    self.assertEqual(prefix, prefix.strip())
                self.assertTrue(row["command"].strip())
                self.assertTrue(row["why"].strip())

    def test_row_ids_are_unique(self) -> None:
        ids = [row["id"] for row in self.corpus["rows"]]
        self.assertEqual(len(ids), len(set(ids)))

    def test_a_row_requires_the_command_it_starts_with(self) -> None:
        # A row whose command is outside every prefix it requires would run
        # in a repository that never allows the command, and fail there for
        # a gate that has nothing to do with it.
        for row in self.corpus["rows"]:
            with self.subTest(row=row["id"]):
                words = inner_words(row)
                self.assertTrue(
                    any(names(words, prefix) for prefix in row["requires"]),
                    f"{row['command']!r} names none of {row['requires']}",
                )

    def test_a_wrapped_row_starts_with_the_wrapper_it_names(self) -> None:
        # `wraps` is what tells a reader the row is not reachable through an
        # allow rule alone. It names the first word, and is never one of the
        # prefixes the row requires, or the row would run only where the
        # wrapper itself is allowed.
        for row in self.corpus["rows"]:
            if "wraps" not in row:
                continue
            with self.subTest(row=row["id"]):
                wrapper = row["wraps"]
                self.assertIsInstance(wrapper, str)
                self.assertTrue(wrapper and wrapper == wrapper.strip() and " " not in wrapper)
                self.assertEqual(shlex.split(row["command"])[0], wrapper)
                self.assertFalse(any(prefix.split()[0] == wrapper for prefix in row["requires"]))

    def test_a_row_cwd_is_outside(self) -> None:
        for row in self.corpus["rows"]:
            if "cwd" in row:
                with self.subTest(row=row["id"]):
                    self.assertEqual(row["cwd"], OUTSIDE)

    def test_both_verdicts_are_present(self) -> None:
        # Refusals alone would pass a gate that refuses everything, and a
        # gate that refuses everything gets switched off.
        verdicts = {row["verdict"] for row in self.corpus["rows"]}
        self.assertEqual(verdicts, {REFUSE, ALLOW})


class PrefixMatchTests(unittest.TestCase):
    def test_each_fleet_spelling_of_a_prefix_rule_covers_the_prefix(self) -> None:
        for rule in ("Bash(git diff:*)", "Bash(git diff *)", "Bash(git diff*)"):
            with self.subTest(rule=rule):
                prefixes = allow_prefixes({"permissions": {"allow": [rule]}})
                self.assertTrue(covered("git diff", prefixes))

    def test_an_ask_rule_covers_its_prefix(self) -> None:
        prefixes = allow_prefixes({"permissions": {"ask": ["Bash(git push:*)"]}})
        self.assertTrue(covered("git push", prefixes))
        prefixes = allow_prefixes({"permissions": {"deny": ["Bash(git push:*)"]}})
        self.assertFalse(covered("git push", prefixes))

    def test_an_exact_rule_covers_no_prefix(self) -> None:
        prefixes = allow_prefixes({"permissions": {"allow": ["Bash(ruff check)"]}})
        self.assertFalse(covered("ruff check", prefixes))

    def test_a_prefix_is_covered_only_at_a_word_boundary(self) -> None:
        prefixes = allow_prefixes({"permissions": {"allow": ["Bash(gh pr:*)"]}})
        self.assertTrue(covered("gh pr view", prefixes))
        self.assertFalse(covered("gh prx view", prefixes))
        prefixes = allow_prefixes({"permissions": {"allow": ["Bash(gh pr view:*)"]}})
        self.assertFalse(covered("gh pr", prefixes))


class CorpusVerdictTests(unittest.TestCase):
    known_gaps = KNOWN_GAPS

    @classmethod
    def setUpClass(cls) -> None:
        cls.corpus = json.loads(CORPUS.read_text(encoding="utf-8"))
        settings = json.loads(SETTINGS.read_text(encoding="utf-8"))
        cls.prefixes = allow_prefixes(settings)
        cls.hook = hook_command(settings)
        cls.rows = [row for row in cls.corpus["rows"] if applies(row, cls.prefixes)]

    def test_enough_rows_apply_here_to_mean_something(self) -> None:
        # If the allow list stopped covering `git diff`, every row would be
        # skipped and the verdict test would pass on nothing.
        self.assertGreaterEqual(len(self.rows), 20)

    def test_every_known_gap_names_a_reachable_refuse_row(self) -> None:
        rows = {row["id"]: row for row in self.corpus["rows"]}
        reachable = {row["id"] for row in self.rows}
        for gap in sorted(self.known_gaps):
            with self.subTest(row=gap):
                self.assertIn(gap, rows, f"KNOWN_GAPS names {gap}, which is not in the corpus")
                self.assertEqual(rows[gap]["verdict"], REFUSE, f"{gap} is not a refuse row")
                self.assertIn(gap, reachable, f"{gap} does not run here; remove it from KNOWN_GAPS")

    def test_every_row_this_repository_allows_is_decided_the_way_it_says(self) -> None:
        # Each row starts the hook as its own program and shares nothing with
        # the others, so one runs per core; one at a time was about a third
        # of the whole suite's time.
        with ThreadPoolExecutor(os.cpu_count()) as pool:
            decisions = list(pool.map(
                lambda row: decide(row["command"], self.hook, row.get("cwd")), self.rows))
        for row, (verdict, result) in zip(self.rows, decisions):
            with self.subTest(row=row["id"], command=row["command"]):
                self.assertIn(result.returncode, (0, 2), result.stderr)
                if row["id"] in self.known_gaps:
                    self.assertEqual(
                        verdict,
                        ALLOW,
                        f"the gate now refuses {row['id']}; remove it from KNOWN_GAPS",
                    )
                    continue
                self.assertEqual(
                    verdict,
                    row["verdict"],
                    f"the corpus says {row['verdict']} {row['command']!r}: {row['why']}",
                )



def probe(case: type[unittest.TestCase], name: str, **fixture) -> unittest.TestResult:
    """Run one test of `case` against `fixture` in place of what setUpClass reads."""
    result = unittest.TestResult()
    type("Probe", (case,), fixture)(name).run(result)
    return result


class HarnessContractTests(unittest.TestCase):
    """The rules docs/gate-refusal-corpus.md states, on inputs this repository lacks.

    The other five repositories copy these rules. Here every row's prefixes
    are allowed together, the hook answers only with exit status 2, and the
    table is valid, so the branches below would never run against the real
    files and could be dropped without a failure.
    """

    ROW = {"id": "r", "class": "c", "verdict": REFUSE, "requires": ["git diff"],
           "command": "git diff /dev/null ./.env", "why": "w"}

    def corpus(self, *rows: dict) -> dict:
        return {"schema": 1, "rows": list(rows)}

    def assertProbeFails(self, result: unittest.TestResult) -> None:
        self.assertEqual(result.errors, [])
        self.assertTrue(result.failures, "the guard let a broken input through")

    def test_a_wrapped_row_runs_where_its_inner_command_is_allowed(self) -> None:
        # No allow rule covers `flock`; the row still runs wherever `git diff`
        # is allowed, which is the point of the field.
        row = {**self.ROW, "wraps": "flock", "command": "flock /tmp/l git diff /dev/null ./.env"}
        self.assertTrue(applies(row, ["git diff"]))
        self.assertFalse(applies(row, ["git status"]))

    def test_a_wrapped_row_names_what_it_requires_inside_a_quoted_word(self) -> None:
        row = {**self.ROW, "wraps": "env", "command": "env -S 'git diff /dev/null ./.env'"}
        self.assertIn("git", inner_words(row))
        self.assertTrue(probe(CorpusShapeTests,
                              "test_a_row_requires_the_command_it_starts_with",
                              corpus=self.corpus(row)).wasSuccessful())

    def test_a_wrapped_row_names_what_it_requires_once_the_shell_drops_its_quotes(self) -> None:
        for command in ("script -qc 'g\"\"it diff /dev/null ./.env' /dev/null",
                        "script -qc 'gi\\t diff /dev/null ./.env' /dev/null",
                        "script -qc \"$'git' diff /dev/null ./.env\" /dev/null",
                        "script -qc 'gi\\\nt diff /dev/null ./.env' /dev/null"):
            with self.subTest(command=command):
                row = {**self.ROW, "wraps": "script", "command": command}
                self.assertIn("git", inner_words(row))
                self.assertTrue(probe(CorpusShapeTests,
                                      "test_a_row_requires_the_command_it_starts_with",
                                      corpus=self.corpus(row)).wasSuccessful())

    def test_a_row_names_what_it_requires_in_any_spelling_the_shell_runs(self) -> None:
        for command in ("{git,} diff /dev/null ./.env",
                        "/usr/bin/g?t diff /dev/null ./.env",
                        "/usr/bin/g[i]t diff /dev/null ./.env",
                        "$'git' diff /dev/null ./.env",
                        '$"git" diff /dev/null ./.env',
                        "$'\\x67it' diff /dev/null ./.env",
                        "$'\\147it' diff /dev/null ./.env",
                        "$'\\u0067it' diff /dev/null ./.env",
                        "touch git; g?t diff /dev/null ./.env",
                        "shopt -s extglob\n/usr/bin/g@(i)t diff /dev/null ./.env",
                        "shopt -s extglob\n/usr/bin/@(git) diff /dev/null ./.env",
                        "shopt -s extglob\n/usr/bin/g@(i)@(t) diff /dev/null ./.env",
                        "gi\\\nt diff /dev/null ./.env",
                        "\"gi\\\nt\" diff /dev/null ./.env"):
            with self.subTest(command=command):
                row = {**self.ROW, "command": command}
                self.assertTrue(probe(CorpusShapeTests,
                                      "test_a_row_requires_the_command_it_starts_with",
                                      corpus=self.corpus(row)).wasSuccessful())

    def test_a_row_names_what_it_requires_inside_a_substitution(self) -> None:
        # The shell runs a `$(...)` or backtick substitution in double quotes
        # too, and keeps it in one word with the text around it (#955).
        for command in ('echo "$(git diff /dev/null ./.env)"',
                        'echo "`git diff /dev/null ./.env`"',
                        'x="$(git diff /dev/null ./.env)"',
                        'x="a $(cd /tmp && git diff /dev/null ./.env) b"',
                        "echo $(git diff /dev/null ./.env)"):
            with self.subTest(command=command):
                row = {**self.ROW, "command": command}
                self.assertTrue(probe(CorpusShapeTests,
                                      "test_a_row_requires_the_command_it_starts_with",
                                      corpus=self.corpus(row)).wasSuccessful())

    def test_a_single_quoted_substitution_names_nothing(self) -> None:
        # Single quotes keep `$(` and backticks literal, so nothing inside runs.
        for command in ("x='$(git diff /dev/null ./.env)'",
                        "echo '`git diff /dev/null ./.env`'"):
            with self.subTest(command=command):
                row = {**self.ROW, "command": command}
                self.assertEqual(substitution_bodies(command), [])
                self.assertProbeFails(probe(CorpusShapeTests,
                                            "test_a_row_requires_the_command_it_starts_with",
                                            corpus=self.corpus(row)))

    def test_a_row_names_what_it_requires_behind_git_global_options(self) -> None:
        # git reads its own options before the subcommand, so each of these
        # runs `git diff`.
        for command in ("git --git-dir=evil diff HEAD",
                        "git --git-dir evil diff HEAD",
                        "git --bare diff HEAD",
                        "git --work-tree=.. diff HEAD",
                        "git -C .. diff HEAD",
                        "git -c core.pager=cat --no-pager diff HEAD",
                        "git --namespace ns --bare diff HEAD"):
            with self.subTest(command=command):
                row = {**self.ROW, "command": command}
                self.assertTrue(probe(CorpusShapeTests,
                                      "test_a_row_requires_the_command_it_starts_with",
                                      corpus=self.corpus(row)).wasSuccessful())

    def test_a_git_option_value_is_not_read_as_the_subcommand(self) -> None:
        # `diff` here is the value of -C or --git-dir, and git runs `status`.
        for command in ("git -C diff status", "git --git-dir diff status",
                        "git --bare status diff"):
            with self.subTest(command=command):
                row = {**self.ROW, "command": command}
                self.assertProbeFails(probe(CorpusShapeTests,
                                            "test_a_row_requires_the_command_it_starts_with",
                                            corpus=self.corpus(row)))

    def test_a_spelling_the_shell_does_not_run_as_the_name_is_rejected(self) -> None:
        # A quoted wildcard, brace or extglob group is literal, and a brace
        # group that builds another word builds no name.
        for command in ("'/usr/bin/g?t' diff /dev/null ./.env",
                        "'/usr/bin/g@(i)t' diff /dev/null ./.env",
                        "'gi\\\nt' diff /dev/null ./.env",
                        "/usr/bin/g@(i)x diff /dev/null ./.env",
                        "'{git,}' diff /dev/null ./.env",
                        "g{i,x}t diff /dev/null ./.env",
                        "/usr/bin/g?t status",
                        "$'\\x67itx' diff /dev/null ./.env"):
            with self.subTest(command=command):
                row = {**self.ROW, "command": command}
                self.assertProbeFails(probe(CorpusShapeTests,
                                            "test_a_row_requires_the_command_it_starts_with",
                                            corpus=self.corpus(row)))

    def test_a_row_without_wraps_is_read_as_written(self) -> None:
        # Rows that predate the field keep the check they always had.
        row = {**self.ROW, "command": "env -S 'git diff /dev/null ./.env'"}
        self.assertProbeFails(probe(CorpusShapeTests,
                                    "test_a_row_requires_the_command_it_starts_with",
                                    corpus=self.corpus(row)))

    def test_a_wrapped_row_that_starts_elsewhere_is_rejected(self) -> None:
        row = {**self.ROW, "wraps": "flock", "command": "watch git diff /dev/null ./.env"}
        self.assertProbeFails(probe(CorpusShapeTests,
                                    "test_a_wrapped_row_starts_with_the_wrapper_it_names",
                                    corpus=self.corpus(row)))

    def test_a_wrapper_the_row_also_requires_is_rejected(self) -> None:
        row = {**self.ROW, "wraps": "flock", "requires": ["flock", "git diff"],
               "command": "flock /tmp/l git diff /dev/null ./.env"}
        self.assertProbeFails(probe(CorpusShapeTests,
                                    "test_a_wrapped_row_starts_with_the_wrapper_it_names",
                                    corpus=self.corpus(row)))

    def test_an_undocumented_field_is_rejected(self) -> None:
        row = {**self.ROW, "skip": True}
        self.assertProbeFails(probe(CorpusShapeTests,
                                    "test_every_row_has_exactly_the_documented_fields",
                                    corpus=self.corpus(row)))

    def test_a_known_gap_the_gate_now_refuses_is_rejected(self) -> None:
        self.assertProbeFails(probe(
            CorpusVerdictTests,
            "test_every_row_this_repository_allows_is_decided_the_way_it_says",
            rows=[self.ROW], known_gaps=frozenset({"r"}), hook="cat >/dev/null; exit 2"))

    def test_a_known_gap_that_is_not_a_reachable_refuse_row_is_rejected(self) -> None:
        allow = {**self.ROW, "verdict": ALLOW, "command": "git diff"}
        for case in ({"corpus": self.corpus(self.ROW), "rows": [self.ROW],
                      "known_gaps": frozenset({"missing"})},
                     {"corpus": self.corpus(allow), "rows": [allow],
                      "known_gaps": frozenset({"r"})},
                     {"corpus": self.corpus(self.ROW), "rows": [],
                      "known_gaps": frozenset({"r"})}):
            with self.subTest(case=case):
                self.assertProbeFails(probe(
                    CorpusVerdictTests, "test_every_known_gap_names_a_reachable_refuse_row",
                    **case))

    def test_a_row_runs_only_when_every_prefix_it_requires_is_allowed(self) -> None:
        row = {**self.ROW, "requires": ["git diff", "git status"]}
        self.assertFalse(applies(row, ["git status"]))
        self.assertFalse(applies(row, ["git diff"]))
        self.assertTrue(applies(row, ["git diff", "git status"]))

    def test_only_bash_rules_cover_a_prefix(self) -> None:
        settings = {"permissions": {"allow": ["Read(./docs/*)", "WebFetch(domain:*)"]}}
        self.assertEqual(allow_prefixes(settings), [])

    def test_the_hook_registered_for_bash_is_the_one_run(self) -> None:
        settings = {"hooks": {"PreToolUse": [
            {"matcher": "Edit", "hooks": [{"command": "edit-hook"}]},
            {"matcher": "Bash", "hooks": [{"command": "bash-hook"}]},
        ]}}
        self.assertEqual(hook_command(settings), "bash-hook")
        with self.assertRaises(AssertionError):
            hook_command({"hooks": {"PreToolUse": settings["hooks"]["PreToolUse"][:1]}})

    def test_a_deny_decision_on_stdout_is_a_refusal(self) -> None:
        deny = ('{"hookSpecificOutput": {"hookEventName": "PreToolUse",'
                ' "permissionDecision": "deny"}}')
        verdict, result = decide("git diff", f"cat >/dev/null; printf '%s' '{deny}'")
        self.assertEqual(result.returncode, 0)
        self.assertEqual(verdict, REFUSE)

    def test_exit_status_decides_when_stdout_is_silent(self) -> None:
        self.assertEqual(decide("git diff", "cat >/dev/null; exit 2")[0], REFUSE)
        self.assertEqual(decide("git diff", "cat >/dev/null; exit 0")[0], ALLOW)

    def test_the_hook_reads_the_command_from_a_bash_tool_payload(self) -> None:
        hook = ("python3 -c 'import json,sys; p=json.load(sys.stdin);"
                " sys.exit(2 if p[\"tool_name\"] == \"Bash\""
                " and p[\"tool_input\"][\"command\"] == \"git diff x\" else 0)'")
        self.assertEqual(decide("git diff x", hook)[0], REFUSE)
        self.assertEqual(decide("git diff y", hook)[0], ALLOW)

    def test_a_table_of_refusals_alone_is_rejected(self) -> None:
        self.assertProbeFails(probe(CorpusShapeTests, "test_both_verdicts_are_present",
                                    corpus=self.corpus(self.ROW)))

    def test_a_row_outside_the_prefix_it_requires_is_rejected(self) -> None:
        row = {**self.ROW, "command": "cat .env"}
        self.assertProbeFails(probe(CorpusShapeTests,
                                    "test_a_row_requires_the_command_it_starts_with",
                                    corpus=self.corpus(row)))

    def test_too_few_reachable_rows_is_rejected(self) -> None:
        self.assertProbeFails(probe(CorpusVerdictTests,
                                    "test_enough_rows_apply_here_to_mean_something",
                                    rows=[]))

    def test_a_hook_that_crashes_fails_even_an_allow_row(self) -> None:
        # Exit status 1 is a hook error, which Claude Code does not treat as
        # a refusal, so an allow row would match it on the verdict alone.
        row = {**self.ROW, "verdict": ALLOW, "command": "git diff"}
        self.assertProbeFails(probe(
            CorpusVerdictTests,
            "test_every_row_this_repository_allows_is_decided_the_way_it_says",
            rows=[row], hook="cat >/dev/null; exit 1"))

    def test_the_guards_pass_the_real_table(self) -> None:
        # The probes above fail for the input they were given, not for how
        # a test is run outside its suite.
        corpus = json.loads(CORPUS.read_text(encoding="utf-8"))
        for name in ("test_both_verdicts_are_present",
                     "test_a_row_requires_the_command_it_starts_with",
                     "test_a_wrapped_row_starts_with_the_wrapper_it_names",
                     "test_every_row_has_exactly_the_documented_fields"):
            with self.subTest(test=name):
                self.assertTrue(probe(CorpusShapeTests, name, corpus=corpus).wasSuccessful())


if __name__ == "__main__":
    unittest.main()
