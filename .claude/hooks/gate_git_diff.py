#!/usr/bin/env python3
"""Refuse the `git` arguments that reach a file the index does not hold.

`.claude/settings.json` allows `Bash(git diff:*)` and `Bash(git log:*)`
outright, and denies `Read(./cosign.key)`, `Read(./.env)`, `Read(**/*.pem)`
and the two SSH key patterns. Those two statements are only consistent while
`git` cannot open a path the way the Read tool would, and by default it can:

* `git diff --no-index <a> <b>` diffs two arbitrary paths on the filesystem,
  printing both whole when one of them is `/dev/null`.
* `git diff --output=<path>` and `git log --output=<path>` create or truncate
  an arbitrary file, which makes "reads" the wrong word for the command.
* `-O<path>` names an order file, a third path outside the index, and
  arrives as `-aO<path>` as readily as on its own: git bundles short
  options into one word.
* `git diff <(true) <path>` is `--no-index` again: bash replaces the
  process substitution with a `/dev/fd/N` path, which is outside the
  checkout, and git prints `<path>` whole beside it.
* `git diff HEAD >cosign.pub` is `--output` in the shell's own spelling: bash
  opens the target for writing before git starts, so the file is truncated
  whatever git then prints, and `>>`, `>|`, `&>`, `2>err`, `>&file` and
  `<>file` each open a path the same way. Bash also lets the redirection
  precede the command name, so `>cosign.pub git diff HEAD` is the same
  command -- and shlex hands that `>` back as the first token of the
  segment, where a scan that took the first token for the command name saw
  no `git` at all and checked nothing else in the segment either.
* `git log --stdin <.env` reads the file git is handed on standard input
  as a list of revisions, and the first line that is not one ends the run
  with `fatal: bad revision '<that line>'` -- the first `NAME=value` line of
  a `.env`, value included. `git diff` and `git show` take `--stdin` too,
  and bash opens the redirection whatever git's own arguments are, so the
  target of an input redirection on a git command is checked the way an
  operand is: inside the checkout, none of the deny shapes, spelled out.
* `git diff $(echo /dev/null) ./cosign.key` is `--no-index` once more: bash
  rebuilds the word before git runs, and the gate reads words as typed. A
  `$VAR`, a `${VAR}`, a `$(...)` or `` `...` `` substitution and a `$'...'`
  escape (`--outpu$'\x74'=cosign.pub` is `--output=cosign.pub`) each spell
  an argument this hook cannot see, so a word carrying an unquoted `$` or
  backtick is refused; a single-quoted one (`--format='%h $x'`) is a literal
  to bash and passes.

A `Read(...)` rule gates the Read tool and never sees a path that arrives as
an argument to Bash, and every form above matches the allowed prefix, so none
of them raises a prompt. This hook is what makes the deny rules true of the
whole tool surface rather than of one tool. The same reasoning bounds the
redirection and `$` rules: they are read only for the subcommands an allow
row covers (ALLOWED_GIT_SUBCOMMANDS), because `git commit -m "$(cat <<'EOF'
...)"` and `git checkout -b fix/$ISSUE` match no allow row and Claude Code
prompts for them on its own. The option and operand rules still read every
git invocation.

The redirection is not git's alone. Thirteen other allow rows in
`.claude/settings.json` carry a trailing `:*` -- "this command with any
arguments" -- and an output redirection is part of the string that rule
matches, so `shellcheck contrib/aib >cosign.pub` truncated the trust anchor
before a line was linted (bash opens the target first, so the file is
emptied even when the command then fails) and `hadolint Containerfile
>.claude/settings.json` overwrote the file holding these rules, both with no
prompt. Those commands are named in GATED_PREFIXES, and an output
redirection inside any of them is refused the way one inside a git
invocation is; descriptor forms, input redirections, pipes and a command no
allow rule covers are left alone. The rows with no `:*` (`ruff check`,
`actionlint`, the exact test commands) need no entry: a redirection makes
the string match none of them and Claude Code prompts.

Nor is the *read* git's alone. `Bash(shellcheck:*)` is allowed outright too,
and ShellCheck prints the **source line** above every diagnostic it reports,
so pointing it at a denied file prints that file back: `shellcheck ./.env`
prints every unexported `NAME=value` line, values included, and `shellcheck
./cosign.key` prints the key's `-----BEGIN-----` line and its base64 body,
because a line of base64 ending in `=` is an assignment to ShellCheck and
each one earns an `SC2034` with the line above it. It is a lossy `cat`, and
for the shapes the deny rules name the loss is nothing that matters. No
permission pattern closes it, because those match by prefix:
`Bash(shellcheck tests/*)` still matches `shellcheck tests/x.sh
/home/me/.aws/credentials`. So a shellcheck invocation gets an operand scan
of its own (see shellcheck_refusal()): every operand must stay inside the
checkout and must not carry one of the `Read(...)` deny shapes. A glob is
expanded here and each file it names is checked, which is what keeps this
repository's own lint command -- it ends in `tests/e2e/*.sh` -- working; a
brace or an unquoted leading `~` is refused instead, since `{x,.env}` is two
words to bash and `~` is `$HOME`, and neither is a spelling any lint run
here needs.

`Bash(hadolint:*)` is allowed outright as well, and hadolint, too, prints
part of a file it cannot parse. It does not print the line, but its parse
error echoes the unexpected input at the error position: one character at
the pinned v2.15.1 (`hadolint ~/.vault-token` prints the first character of
the token), possibly more from a newer parser. What it echoes is the start
of a file that is not a Dockerfile, and how much of it is the parser's to
decide, not this gate's. hadolint is therefore held to the same rule as
shellcheck (see hadolint_refusal()): every operand, every option value and every input
redirection must stay inside the checkout and carry none of the deny shapes.

Not every operand arrives in the argv, either. `SHELLCHECK_OPTS` is not a
list of options despite the name: ShellCheck splits it and prepends it to its
own argument list, operands included, so `SHELLCHECK_OPTS=./.env shellcheck
contrib/aib` lints the `.env` as well and prints its lines back while the
argv the operand scan reads names only `contrib/aib`. It is one of a family:
`GIT_EXTERNAL_DIFF` names a program git runs on every file it diffs,
`GIT_CONFIG_*` and `GIT_DIR` re-point what git reads, `PYTHONPATH` puts a
module of its own ahead of the audit's imports, and `LD_PRELOAD` loads code
into any of them. Each stands *before* the command name, so a refusal scoped
to the invocation it feeds catches only the leading spelling, and bash has
eight others: `VAR+=x cmd` (appending to an unset variable creates it),
`env VAR=x cmd`, `env -i`, `env 'VAR'=x`, `env -S'VAR=x cmd'`,
`--split-string=`, `export VAR=x; cmd`, and `declare -x` / `typeset -x` in a
segment of its own with no gated command in it at all. So a word assigning
one of those names is refused wherever it stands and whatever value it
carries -- no pre-approved command needs any of them set, which is what lets
the rule be unconditional rather than a judgement about which values are
harmless. Scripts here do set some: tests/e2e/coverage_scenarios.sh passes
COVERAGE_FILE to `podman run`. Running the script is unaffected, since only
the typed command is read, but typing that line is refused. Unconditional also
closes what scoping it to "a string that also runs a gated command" cannot: the
Bash tool's shell outlives one call, so an `export` approved on its own would
still be in the environment of the next
call's `git diff`. See REFUSED_ENVIRONMENT and assigned_environment().

The name a command is spelled with is the last of that family. A path
(`/usr/bin/git`), a wrapper (`env`, `command`, `nice`, `timeout`, `noglob`)
and a brace (`{,git} diff` -- bash drops the empty word and runs git) all
reach the same tool while spelling the name differently, and a scan that
read only the first word of the segment found no gated command in any of
them and checked nothing else. command_words() steps over the shell's own
words to the name, and gated_prefix() and git_arguments() both read the
result, so the git half and the redirection half of this hook see the same
command.

It runs on `PreToolUse` for `Bash` and exits 2 -- the blocking code, whose
stderr goes back to the model as the reason -- when a command carries one of
the reaches described here: a refused `git` argument, a writing redirection on
a gated command, a refused environment assignment, a shellcheck operand
outside the checkout, and the rest of the scans below. It also exits 2 when
it cannot check the command at all: hook input that is not JSON, a command
that is not a string, and a command whose shell words cannot be read (see
refusal()). Anything else exits 0 and is left alone, so `git diff`, `git diff
-- path`, `git log -p` and range arguments such as `HEAD..main` are
unaffected. The body of a quoted-delimiter here-document is data rather than
shell and is not read as words (see drop_quoted_heredoc_bodies()), unless a
shell is what reads it.

Operands are judged lexically: absolute, or carrying a `..` path component.
Resolving them with `realpath` and comparing against the checkout root reads
as the stricter test and is not one, because it folds `..` away before
comparing -- a sibling checkout resolves to an allowed prefix while still
naming a denied file.

Three limits of the shellcheck scan, stated rather than implied. A glob is
expanded against the directory this hook runs in, which is the session's
working directory rather than the checkout root, and against the files that
exist when it runs; a file created between the check and the command is the
one case where the words bash builds are not the words checked here. And a
`shellcheck -x` run whose target names an outside file in a `source`
directive reads that file on the operands' behalf: the operands are checked,
what the tool then opens for them is not. `-x` is load-bearing in this
repository's own lint command, so it is not refused, and on its own it
follows a source only to resolve names, printing nothing from the file.
`--check-sourced` (`-a`) is what turns that follow into a report -- every
diagnostic in the sourced file, source line above each -- and the script
doing the sourcing needs no file on disk: `shellcheck -s bash -x -a - <<<
'source ./.env'` prints the `.env` back. Nothing here lints with `-a`, so it
is refused in every spelling ShellCheck accepts (see
shellcheck_check_sourced()). And the environment
rule reads the word rather than the command it belongs to, so a word that
merely quotes the assignment is refused with one that makes it: search for
a variable by its name alone (`grep -n SHELLCHECK_OPTS docs/SECURITY-AI.md`)
rather than with the `=` attached.

Three shapes of the same corpus (#428) are decided the other way, and are
written here rather than left undecided:

* The pager. `GIT_PAGER=prog git log` runs nothing: git spawns a pager only
  when stdout is a terminal, and a command run by the Bash tool has a pipe,
  which is also why `PAGER=cat git log` stays unprompted. Held by a reach
  test rather than by this paragraph, so a git that changed it would fail.
* `GIT_SSH_COMMAND`, `GIT_ASKPASS` and `GIT_EDITOR` name programs git runs
  for a connection or an edit. `git diff`, `git log` and `git status` are the
  whole of the allow list and make neither, so no rule here reaches them.
* `PYTHONSTARTUP` is read by an interactive interpreter only, and
  `PYTEST_ADDOPTS` by a pytest this repository's rules never start: the
  `python3` rows are `python3 -m unittest discover -s tests` and the
  `--skip-upstream` audit.

A fourth was decided that way and was wrong (#479). A glob in a git word was
left to bash on the reasoning that a pattern cannot name a file outside the
working directory without a `/`, a `..` or a `~` in it, each refused by
unsafe_operand(). It cannot -- but it can name an *option*: with a file named
`--output=cosign.pub` in the working directory (the Write tool can create
one), `git diff HEAD --outp*` reaches git as `--output=cosign.pub` and
overwrites the trust anchor, and `git diff .env*` hands git two untracked
files as operands with the word as typed carrying neither. refused_long()
reads the word as typed; bash rewrites it first. So an unquoted `*`, `?` or
`[` in any word after `git` is refused, read off the masked twin the way the
podman and shellcheck scans read theirs, which leaves a quoted pathspec (`git
diff -- 'tests/*.py'`, git's own globbing) and a glob on another command of
the same string alone. The shellcheck scan still expands its own globs,
because there each file the pattern names is checked and a lint command
this repository's own checks name ends in `tests/e2e/*.sh`.

One wrapper is refused rather than stepped over. `xargs` adds words it
reads from standard input, or from the file its `-a` names, to the command
it runs, so `xargs git diff <list.txt`, with `/dev/null` and `./cosign.key`
the two lines of that file, hands git the two operands `--no-index` needs
while this string names neither of them -- and Claude Code's matcher reads
`xargs git diff` as `git diff`, so the allow rule approves it and nothing
prompts. No scan of this string can check words that are not in it, so an
`xargs` that runs git or a GATED_PREFIXES command is refused wherever it
stands among the wrappers (see xargs_fed_command()). One in front of a
command no rule covers (`xargs echo`, `xargs grep -n git`) is left alone:
Claude Code prompts for that on its own.

A program this hook does not step over can still run the words after it, or
a string it hands to a shell -- `setarch x86_64 git diff ...`, `prlimit git
diff ...`, `sh -c '...'`, `script -qc '...'`. No allow rule covers them, so
the default mode prompts, but bypass and auto modes do not (#772); so a
command such a program would run is read on its own and refused when it
would be refused standing alone (see unlisted_program_command()).

Nor does the command have to be an argument. A shell with no script reads its
program from standard input, so `echo 'git diff --no-index a b' | bash`, the
same through `printf`, `bash <<< '...'` and `bash <<'EOF'` all run git while
the string holds no git command (#1128). Text the string itself prints or
writes into such a shell is read as a command of its own and refused when it
would be refused standing alone (see shell_fed_refusal()). `source /dev/stdin`
runs such text in this shell and is read the same way.

Nor does a command always run where it is written. A function's body runs when
it is called, a trap action at exit or on a signal, and a loop's body again on
each pass, so `f() { git diff -- a .env; }; cd /tmp; f` runs git in /tmp. A
directory change that leaves the checkout is held against those too (see
runs_after_change()).

And one residual, which a `PreToolUse` hook reading one command string cannot
close: a wrapper that takes its command from somewhere this hook cannot read
-- a file, another program's output, an environment variable -- reaches any
tool. None
of those matches an allow rule, so Claude Code prompts for them in the
default mode.
"""

from __future__ import annotations

import fnmatch
import glob
import importlib.machinery
import itertools
import json
import os
import re
import shlex
import signal
import subprocess
import sys
import time
from collections.abc import Iterable, Iterator
from pathlib import Path
from typing import NamedTuple

# Long options that reach outside the index, by the name git knows them by.
# Matched against unambiguous-prefix abbreviations too: git resolves any
# unambiguous prefix of an option, and refusing the ambiguous ones as well
# costs nothing -- git rejects those itself.
REFUSED_LONG = ("no-index", "output", "ext-diff")

# Short options that take a path, by letter. `O` is the order file.
REFUSED_SHORT = frozenset("O")

# Short options of `git diff` and `git log` that take a value. git bundles
# single-letter options into one word and reads the value of the first
# value-taking letter from whatever follows it in that word, so `-aOorder`
# is `-a -O order` while `-SOrder` is `-S Order`. This set is where the walk
# in refused_short() stops reading letters as options. A letter missing from
# it is walked past as a boolean, which can only over-refuse -- the value
# of an unlisted option gets read as more options -- and never lets an `O`
# through; a letter wrongly listed here would.
VALUED_SHORT = frozenset("BCGILMOSUXln")

# Options git takes *before* a subcommand, which move the repository it acts
# on or inject configuration into it. `-c diff.external=<command>` is the
# shortest path from a permitted `git diff` to running an arbitrary program,
# and `--git-dir` points the whole command at another checkout. Position
# matters: `git log -c` and `git diff -C` are ordinary diff options and are
# left alone, so these are only refused ahead of the subcommand.
# `--upload-pack` and `--receive-pack` name a program to run at the other end
# of a connection. git takes neither before a subcommand today -- they are
# options of `fetch`, `clone` and `push`, none of which any allow rule covers
# -- so they are listed against a git that starts accepting them there rather
# than for a hole that is open now (#428).
# `--bare` is `--git-dir=.`: it names the working directory as the
# repository, which is the "explicit" form `safe.bareRepository=explicit`
# (the `.claude/settings.json` env) still permits, so a bare repository a
# branch commits runs its own config's programs under `git --bare log -p`.
# `--shallow-file PATH` reads PATH as the shallow list and quotes the first
# line it cannot parse (`fatal: bad shallow line: <line of .env>`), a file
# the index does not hold; it is an internal option nothing ordinary types.
REFUSED_GLOBAL = (
    "-c",
    "-C",
    "--bare",
    "--config-env",
    "--exec-path",
    "--git-dir",
    "--work-tree",
    "--namespace",
    "--shallow-file",
    "--upload-pack",
    "--receive-pack",
)

# git's global options that may take their value as the next word
# (`--attr-source HEAD`, `--git-dir evil`) rather than after `=`. The words
# ahead of the subcommand are read one at a time, so without this the value
# would be read as the subcommand and every option after it would go unread:
# `git --attr-source HEAD --git-dir=evil log -p` stopped at `HEAD` and ran
# `--git-dir` unchecked (#889). The refused ones are listed too, so the walk
# is right on its own and not only because they stop it first.
GLOBAL_VALUE_NEXT = frozenset(
    {
        "-c",
        "-C",
        "--attr-source",
        "--config-env",
        "--git-dir",
        "--namespace",
        "--shallow-file",
        "--super-prefix",
        "--work-tree",
    }
)

# Environment variables with the same reach, and what each one reaches. A
# variable is one row: the name, as an fnmatch pattern so a numbered family
# (`GIT_CONFIG_KEY_0`) is one entry, and the clause the refusal is built from.
# Every row is refused wherever the word assigning it stands -- see
# assigned_environment() for the spellings -- so the list is names that reach
# a command `.claude/settings.json` allows, not names that merely look
# dangerous; the four decided the other way are in the module docstring.
REFUSED_ENVIRONMENT = (
    (
        "GIT_EXTERNAL_DIFF",
        "names a program git runs on every file it diffs",
    ),
    (
        "GIT_CONFIG*",
        "injects configuration into git before the subcommand runs, which is "
        "what `-c diff.external=` does in git's own spelling",
    ),
    (
        "GIT_EXEC_PATH",
        "re-points the directory git finds its own helper programs in, which "
        "is what `--exec-path` does in git's own spelling -- a git-difftool--"
        "helper planted there runs when `git difftool` matches the git diff:* "
        "allow row",
    ),
    (
        "GIT_DIR",
        "re-points the repository the command reads",
    ),
    (
        "GIT_COMMON_DIR",
        "re-points the repository's common directory, whose config git reads "
        "in place of the checkout's own -- a diff.external there runs on every "
        "file the diff touches",
    ),
    (
        "GIT_TRACE*",
        "makes git append its trace to the file an absolute-path value names, "
        "the write --output makes, on any git command; trace to the terminal "
        "by leaving the variable off and reading the error output instead",
    ),
    (
        "GIT_WORK_TREE",
        "re-points the tree the command compares against",
    ),
    (
        "GIT_INDEX_FILE",
        "re-points the index the command diffs against",
    ),
    (
        "GIT_NAMESPACE",
        "re-points the refs the command resolves",
    ),
    (
        "GIT_OBJECT_DIRECTORY",
        "re-points the object store the command reads",
    ),
    (
        "GIT_ALTERNATE_OBJECT_DIRECTORIES",
        "adds an object store the command reads",
    ),
    (
        "HOME",
        "re-points the folder git reads its global configuration from, "
        "`$HOME/.gitconfig` -- a branch can commit one that sets "
        "diff.external, and git diff then runs that program. HOME is "
        "already exported, so `HOME=dir; git diff` reaches git as surely "
        "as `HOME=dir git diff` does",
    ),
    (
        "XDG_CONFIG_HOME",
        "re-points the folder git reads `git/config` from, the same global "
        "configuration `$HOME/.gitconfig` is",
    ),
    (
        "PATH",
        "re-points where bash looks up every command name after it, so "
        "`PATH=planted:$PATH git log -1` runs a file named git that a branch "
        "committed in planted/ instead of git. PATH is already exported, so "
        "`PATH=dir; git log` reaches it as surely as the leading spelling, and "
        "the value is not read because a prefix, a replacement and an append "
        "are one word apart",
    ),
    (
        "SHELLCHECK_OPTS",
        "is not a list of options despite the name -- shellcheck splits it and "
        "prepends it to its own argument list, operands included, so "
        "SHELLCHECK_OPTS=./.env in front of a lint run lints the .env as well "
        "and prints its lines back, past the Read(./cosign.key), Read(./.env) "
        "and Read(**/*.pem) deny rules in .claude/settings.json and with no "
        "such path in the argv the operand scan reads",
    ),
    (
        "PYTHONPATH",
        "puts a module of its own ahead of the audit's imports",
    ),
    (
        "PYTHONHOME",
        "re-points the standard library the audit imports from",
    ),
    (
        "PYTHONUSERBASE",
        "re-points the user site-packages folder, whose usercustomize.py "
        "python3 runs before the first line of the audit or the tests",
    ),
    (
        "PYTHONPYCACHEPREFIX",
        "re-points the folder python3 loads compiled modules from, so a "
        "planted .pyc runs in place of a module the audit or the tests import",
    ),
    (
        "PYTHONPLATLIBDIR",
        "re-points the folder python3 loads its standard library from, so a "
        "planted module runs in place of one the audit or the tests import",
    ),
    (
        "COVERAGE_FILE",
        "names the data file coverage writes, any path included, with no "
        "redirection to stop the allow rule matching",
    ),
    (
        "COVERAGE_DEBUG_FILE",
        "names a file coverage appends its debug output to, any path included",
    ),
    (
        "COVERAGE_RCFILE",
        "names the configuration coverage reads in place of .coveragerc, which "
        "can list a plugin for it to import and run",
    ),
    (
        "COVERAGE_FORCE_CONFIG",
        "names a configuration coverage reads over every other, which can list "
        "a plugin for it to import and run",
    ),
    (
        "COVERAGE_PROCESS_*",
        "hands coverage the configuration for a python3 it starts in, which can "
        "list a plugin for it to import and run",
    ),
    (
        "RUFF_OUTPUT_FILE",
        "names a file ruff overwrites with its report, the same write as `ruff "
        "check > file` with no redirection to stop the allow rule matching",
    ),
    (
        "LD_PRELOAD",
        "loads a library of its own into every one of these commands before a "
        "line is linted or a diff is printed",
    ),
    (
        "LD_AUDIT",
        "loads a library of its own into the dynamic linker of every one of "
        "these commands",
    ),
    (
        "LD_LIBRARY_PATH",
        "re-points the shared libraries every one of these commands loads",
    ),
    (
        "BASH_ENV",
        "names a file bash runs before the first line of every script it "
        "starts, tests/test_entrypoint.sh and tests/test_contrib_aib.sh "
        "included",
    ),
    (
        "SHELLOPTS",
        "turns on shell options in every bash script started after it, and "
        "with xtrace on bash runs the command substitutions in PS4 before "
        "each line it traces",
    ),
    (
        "PS4",
        "is the prompt bash expands before each line it traces, so a command "
        "substitution in it runs a program the script never names",
    ),
    (
        "BASH_FUNC_*",
        "defines a function in every bash script started after it, so a "
        "function named echo runs in place of the echo the script calls",
    ),
    (
        "GH_HOST",
        "sends the token gh authenticates with to another host",
    ),
    (
        "GH_ENTERPRISE_TOKEN",
        "replaces the token gh authenticates with",
    ),
    (
        "JUST_JUSTFILE*",
        "is `--justfile` and `--justfile-name` in just's own spelling, and "
        "`just --fmt --check` prints the line of that file it could not parse "
        "back -- JUST_JUSTFILE=./.env prints the .env's first NAME=value line",
    ),
    (
        "CONTAINERS_CONF",
        "re-points podman's and skopeo's configuration, runtime included",
    ),
    (
        "CONTAINERS_REGISTRIES_CONF",
        "re-points the registries podman and skopeo resolve an image against",
    ),
    (
        "CONTAINERS_STORAGE_CONF",
        "re-points the image store podman reads",
    ),
)

# Shell operators that end one command and begin another. The scan follows
# them so a `git` call after `&&`, in a pipeline or inside `$(...)` is read as
# a command rather than as arguments to the first one.
OPERATORS = frozenset({"&&", "||", ";", "|", "&", "(", ")", "{", "}", "\n"})

# The git subcommands `.claude/settings.json` allows with any arguments, each
# from a `Bash(git <name>:*)` row. The `$` and redirection refusals in
# refusal() exist because those rows approve whatever follows the prefix
# without a prompt, so they hold only for these subcommands: `git commit -m
# "$(cat <<'EOF' ...)"` and `git checkout -b fix/$ISSUE` match no allow row,
# and Claude Code prompts for them on its own (#537). A word that only starts
# with one of these names (`diff-tree`, `logs`) is read as the listed one,
# since a `:*` row matches on the string's prefix. tests/test_git_diff_gate.py
# derives the list from the settings file, so a git row added there fails
# until it is named here.
ALLOWED_GIT_SUBCOMMANDS = ("diff", "log", "status")

# A subcommand as a plain word: lowercase letters, digits and dashes, typed
# with no quote, backslash, `$`, glob or brace that bash would rewrite.
PLAIN_SUBCOMMAND = re.compile(r"[a-z][a-z0-9-]*")

# The allow rows in `.claude/settings.json` that carry a trailing `:*`, other
# than git's, which refusal() covers above: each is a command prefix the
# permission layer approves with any arguments after it, and a shell output
# redirection is part of "any arguments". An output redirection inside one of
# these commands is refused for the reason it is refused inside a git one --
# the shell opens the target before the command runs. The rows with no `:*`
# (`ruff check`, `actionlint`, `python3 -m unittest discover -s tests`, ...)
# are absent on purpose: a redirection makes the string match none of them and
# Claude Code prompts. tests/test_git_diff_gate.py derives this list from the
# settings file rather than restating it, so a rule added there fails until it
# is listed here. Of these commands only podman takes a flag that names a file
# to write (shellcheck and hadolint report to stdout, `just --fmt --check` only
# checks, `maintenance_audit.py` has no output option), and podman's two are
# refused by PODMAN_PROFILE_OPTIONS below; otherwise the redirection is the
# whole of the write primitive on this list.
GATED_PREFIXES = (
    ("shellcheck",),
    ("hadolint",),
    ("python3", "maintenance_audit.py", "--skip-upstream"),
    ("just", "--fmt", "--check"),
    ("skopeo", "inspect"),
    ("podman", "ps"),
    ("podman", "logs"),
    ("podman", "inspect"),
    ("podman", "images"),
    ("podman", "image", "exists"),
    ("gh", "label", "list"),
    ("gh", "search", "issues"),
    ("gh", "search", "prs"),
)
GATED_PREFIX_WORDS = max(len(prefix) for prefix in GATED_PREFIXES)

# podman's persistent global options that open a path for writing and dump a
# pprof profile into it. podman accepts a persistent option after the
# subcommand too, so `podman images --cpu-profile cosign.pub` matches the
# `podman images:*` allow row on its prefix while podman truncates the file --
# the write refusal() refuses for `podman images >cosign.pub`, spelled as an
# option. Both the detached (`--cpu-profile FILE`) and the attached
# (`--cpu-profile=FILE`) spellings are refused anywhere in a podman command
# that matched a GATED_PREFIXES row; podman's flag parser takes no
# abbreviation of a long option, so these are the only spellings podman
# reads. Bash can still build either from a word that spells neither --
# `--cpu-pro{f..f}ile`, `--{cpu,memory}-profile`, `--cpu-profile{,}=x` -- so a
# word with a live brace expansion is refused first; see
# podman_expanding_brace(). A glob builds either one from a file of that name
# in the working directory; see podman_expanding_path().
PODMAN_PROFILE_OPTIONS = ("--cpu-profile", "--memory-profile")


def podman_profile_option(words: list[str]) -> str | None:
    """The first word in a podman invocation that names one of
    PODMAN_PROFILE_OPTIONS, in either spelling, or None."""
    for word in words:
        if word.split("=", 1)[0] in PODMAN_PROFILE_OPTIONS:
            return word
    return None


# skopeo's option for the registries file, the one CONTAINERS_REGISTRIES_CONF
# names in REFUSED_ENVIRONMENT. `skopeo inspect` takes it after the subcommand,
# so `skopeo inspect --registries-conf ./.env docker://x` matches the
# `skopeo inspect:*` allow row on its prefix, and skopeo parses the file as
# TOML before it contacts a registry: the error names the last key it read and
# quotes the bare value it could not, `(last key "API_TOKEN"): expected value
# but found "sekretvalue" instead`, so a `.env` line comes back key and value.
# Both the detached and the attached (`--registries-conf=FILE`) spellings are
# refused; skopeo's flag parser takes no abbreviation of a long option, and
# nothing in this repository passes the option.
SKOPEO_CONFIG_OPTIONS = ("--registries-conf",)


def skopeo_config_option(words: list[str]) -> str | None:
    """The first word in a skopeo invocation that names one of
    SKOPEO_CONFIG_OPTIONS, in either spelling, or None."""
    for word in words:
        if word.split("=", 1)[0] in SKOPEO_CONFIG_OPTIONS:
            return word
    return None


# gh evaluates its --jq (-q) filter with gojq, and gojq's `env` builtin and
# `$ENV` variable are the whole process environment: `gh label list --json
# name --jq env` prints GH_TOKEN and every other exported variable under the
# `gh label list:*` row, and `gh search issues`/`prs` take the same flag. A
# filter reading either is refused. `env` counts only with no identifier
# character on either side and no `.` or `$` before it, since `.env` is a
# field of the JSON gh fetched and `$env` a variable of the filter's own. A
# string literal is not told apart from code (`select(.name == "env")` is
# refused too), because telling them apart means parsing jq here.
GH_JQ_READS_ENV = re.compile(
    r"(?<![A-Za-z0-9_.$])env(?![A-Za-z0-9_])|\$ENV(?![A-Za-z0-9_])"
)


def gh_jq_filters(words: list[str], twins: list[str]) -> list[tuple[str, str]]:
    """Each --jq filter a gh invocation passes, as (word, masked twin).

    gh parses its flags with pflag, which takes `--jq V`, `--jq=V`, `-q V`,
    `-qV`, `-q=V` and `-q` last in a cluster of one-letter flags (`-wq V`,
    `-wqV`). A cluster whose earlier letter takes a value (`-Sq`, a search
    for "q") is read as a filter too, which can only refuse more: a filter
    word is refused for `env`, not allowed for lacking one.
    """
    filters = []
    detached = False
    for word, twin in zip(words, twins, strict=True):
        if detached:
            filters.append((word, twin))
            detached = False
            continue
        if word == "--jq":
            detached = True
        elif word.startswith("--jq="):
            filters.append((word[len("--jq=") :], twin))
        elif word.startswith("-") and not word.startswith("--") and "q" in word:
            value = word.split("q", 1)[1]
            value = value[1:] if value.startswith("=") else value
            if value:
                filters.append((value, twin))
            else:
                detached = True
    return filters


def gh_jq_env_filter(words: list[str], twins: list[str]) -> str | None:
    """The first --jq filter of a gh invocation that reads the environment,
    or that bash rewrites before gh sees it, or None.

    A filter with a live brace, an unquoted `*`, `?` or `[`, or a leading `~`
    in its masked twin is refused as well: `{e,}nv` reaches gh as `env`, and
    a glob can match a file named `env`. Quote a filter that needs brackets
    (`--jq '.[].name'`).
    """
    for value, twin in gh_jq_filters(words, twins):
        if GH_JQ_READS_ENV.search(value) is not None:
            return value
        if (
            EXPANDING_BRACE.search(twin) is not None
            or any(char in twin for char in GLOB)
            or twin.startswith("~")
        ):
            return value
    return None


def podman_expanding_brace(words: list[str], twins: list[str]) -> str | None:
    """The first word of a podman invocation that bash brace-expands before
    podman sees it, or None.

    podman_profile_option() reads each word as typed, and bash rewrites a
    word with a brace expansion in it before podman gets it: `--cpu-pro{f..f}ile`
    is `--cpu-profile` to podman, `--{cpu,memory}-profile` is both options,
    `--cpu-profile{,}=x` is `--cpu-profile=x` twice. The allow rule matched
    the prefix, the profile test saw no option, and podman truncated the
    file all the same (review on #477). Such a word is refused rather than
    expanded, for the reason brace_would_expand() gives: modelling bash's
    expansion in full is where the next hole hides.

    The shape is EXPANDING_BRACE's, read off the masked twin rather than the
    word. Bash expands a brace only when the `{`, the `}` and the `,` or `..`
    between them are all unquoted (`"{a,b}"`, `{a','b}`, `\\{a,b}` and
    `{a\\,b}` all print as typed), and the twin has every quoted or escaped
    character masked, so a brace that is live in the twin is one bash acts
    on. brace_would_expand() reads the word instead and refuses a fully
    quoted brace as its price; podman cannot pay that price, because its
    `--format` takes a Go template that is nothing but braces, and
    `--format '{{.Names}},{{.Status}}'` is an ordinary listing. A quoted
    comma beside a live one (`{a",",b}`) is still refused: the live comma
    stays in the twin. A `${` is refused earlier by expands_at_runtime().
    """
    for word, twin in zip(words, twins, strict=True):
        if EXPANDING_BRACE.search(twin) is not None:
            return word
    return None


def podman_expanding_path(words: list[str], twins: list[str]) -> str | None:
    """The first word of a podman invocation that bash rewrites as a pathname
    before podman sees it -- an unquoted `*`, `?` or `[`, or an unquoted
    leading `~` -- or None.

    The same gap podman_expanding_brace() closes, by the other rewrite: with a
    file named `--cpu-profile=cosign.pub` in the working directory (the Write
    tool can create one), `podman images --cpu-profil*` reaches podman as
    `--cpu-profile=cosign.pub`, and so does a bare `podman images *`. Run for
    real, that overwrote cosign.pub with a profile. Read off the masked twin,
    so a quoted pattern (`podman images 'fedora*'`) is left alone.
    """
    for word, twin in zip(words, twins, strict=True):
        if any(ch in twin for ch in "*?[") or twin.startswith("~"):
            return word
    return None


def podman_extglob_word(positions: list[int], tokens: list[str], masked: list[str]) -> str | None:
    """The word of this segment that an extglob pattern starts with, or None.

    With `shopt -s extglob` on (Fedora's bash-completion turns it on),
    `@(...)`, `+(...)`, `!(...)`, `?(...)` and `*(...)` are one word each and
    match files the way `*` does, so `podman images @(--cpu-profile=cosign.pub)`
    reaches podman as that option beside a file of that name. The tokenizer
    ends the segment at the `(`, so the pattern shows up here as the
    segment's last word ending in one of those five characters, unquoted in
    its masked twin, with a `(` as the very next token (#481).
    A quoted `'@'(x)` masks to `Q`, so it is left alone.
    """
    if not positions:
        return None
    last = positions[-1]
    if last + 1 >= len(tokens) or masked[last + 1] != "(":
        return None
    if masked[last] and masked[last][-1] in "@+!?*":
        return tokens[last]
    return None


# Shell words that stand before the name of the command they run, which a
# leading-words match has to step over the way it steps over an assignment:
# `time shellcheck x >out` and `command shellcheck x >out` are shellcheck's
# redirection, and `env git diff --no-index a b` is git's operand. A wrapper
# is recognised by its last path component, cut at `/` or `\`, both in the
# word as typed -- which is what Claude Code's matcher cuts before it steps
# over the word -- and in the word as bash reads it, but only the bare name,
# `/usr/bin/<name>` and `/bin/<name>`, typed with no quote or backslash, are
# stepped over. Anything else (`./shim/nohup`, `'./shim\nohup'`,
# `/usr/bin\timeout`, which bash reads as `/usr/bintimeout`, `$D/nohup`)
# runs some other file, or none, while the allow rule matched only the words
# after it, so it is refused; see spelled_wrapper_path(). A wrapper's own
# options are not modelled as taking values, so the name is looked for at
# every word after one (`command -p shellcheck x`, `timeout 5 shellcheck x`),
# which can only over-refuse.
# `noglob` is zsh's: bash has no such command and fails, but only after it
# has opened the redirection, and zsh runs the command, so `noglob podman ps
# >out` truncates `out` in either shell, and Claude Code steps over it before
# matching an allow rule as it does `nohup`.
# A wrapper whose command the leading-words match cannot see -- one that
# takes it from somewhere else (`sh -c`, `find -exec`, the string after
# `env -S`), or one this set does not name (OPAQUE_WRAPPERS below) --
# matches no allow rule, so in the default permission mode Claude Code
# prompts for it. That prompt is not the boundary: bypass and auto modes
# prompt for nothing, and the fleet's corpus says every gate refuses the
# protected action behind any wrapper, prompted or not (#772). Those are
# refused by opaque_wrapper_command() rather than stepped over here.
# `xargs` is absent from this set for another reason: its command is a
# word of this string, but the operands it hands that command are not, and
# an allow rule matches `xargs git diff` as readily as `git diff`. Stepping
# over it would check the operands that are written and pass the ones that
# are read from standard input, so it is refused instead; see
# xargs_fed_command().
COMMAND_WRAPPERS = frozenset(
    {
        "time",
        "command",
        "builtin",
        "exec",
        "env",
        "nohup",
        "nice",
        "timeout",
        "stdbuf",
        "setsid",
        "noglob",
    }
)

# Programs that run a command of their own choosing which Claude Code's
# matcher does not step over, so no allow rule covers what they run and the
# words after them are not checked the way COMMAND_WRAPPERS' are. Stepping
# over them would mean modelling each one's options, and those options are
# where the reach is: `chrt -o +0` and `flock -n /tmp/l` take values that
# look like a command, `unshare --wd=DIR` and `find -execdir` move the
# command out of this checkout, `find -exec ... {}` hands it operands that
# are not in this string, and `watch` and `flock -c` hand it to `sh -c` as
# one string. `systemd-run` starts its command as a service, in the home
# folder unless `--working-directory=` or `-p WorkingDirectory=` names
# another, and without this session's environment (#951). `bwrap --chdir DIR`
# and `nsenter --wd=DIR` start their command in DIR, as `unshare --wd` does
# (#958). `flatpak-spawn --directory=DIR` does the same, and its
# `--env=VAR=VALUE` hands the command settings no assignment check reads
# (#958). So a gated command behind one of these is refused outright, whatever
# its own arguments are (#772); see opaque_wrapper_command().
OPAQUE_WRAPPERS = frozenset(
    {
        "flock",
        "watch",
        "taskset",
        "chrt",
        "unshare",
        "ionice",
        "find",
        "systemd-run",
        "bwrap",
        "nsenter",
        "flatpak-spawn",
    }
)

# Programs that print or match their arguments and never run them, so a
# gated command among their words is text, not a command, and
# unlisted_program_command() does not read them. Leaving a program out of
# this set can only over-refuse; a path or quote in the name (`./echo`) is
# some other file and is read like any other program.
ARGUMENT_ONLY_PROGRAMS = frozenset({"echo", "printf", "grep", "egrep", "fgrep"})

# Searchers that read their arguments as patterns and paths, as grep does,
# except through the options each one has that name a program to start:
# ripgrep's --pre and --hostname-bin run the program they name, and ag's
# --pager is started through the shell (popen), so a gated command can be
# that option's value. With none of them among the words, a searcher is read
# like ARGUMENT_ONLY_PROGRAMS, so `rg -n 'git diff --no-index' docs` -- a
# search this repository's own docs invite -- is not taken for the command it
# names. ripgrep takes no abbreviated long option; ag (getopt_long) takes
# any unambiguous prefix, so every prefix of its option counts.
SEARCHER_PROGRAM_OPTIONS: dict[str, tuple[str, ...]] = {
    "rg": ("pre", "hostname-bin"),
    "ag": ("pager",),
}
SEARCHERS_TAKING_PREFIXES = frozenset({"ag"})


# gh's prose options. Their value is the title or text of a pull request, an
# issue, a comment or a release, which gh sends to GitHub and never runs, and
# this repository's pull requests routinely quote the very commands this hook
# refuses (`fix(gate): refuse git diff -O<file>`), so reading those values as
# command strings refused ordinary work that no prompt could then allow. gh
# takes no abbreviated long option (pflag), so the names are matched whole.
GH_PROSE_GROUPS = frozenset({"pr", "issue", "release"})
GH_PROSE_LONG = frozenset({"title", "body", "notes", "subject"})
GH_PROSE_SHORT = frozenset("tbn")


def gh_prose_positions(words: list[str]) -> set[int]:
    """The positions of the words in a `gh pr|issue|release ...` invocation
    that hold a prose option's value: the option word itself when the value
    is attached (`--title=...`, `-tx`), else the word after it."""
    found: set[int] = set()
    if next(iter(words[1:]), "") not in GH_PROSE_GROUPS:
        return found
    for index, word in enumerate(words):
        if word.startswith("--"):
            name, attached, _ = word.removeprefix("--").partition("=")
            if name in GH_PROSE_LONG:
                found.add(index if attached else index + 1)
        elif word.startswith("-") and word.removeprefix("-")[:1] in GH_PROSE_SHORT:
            letter_and_value = word.removeprefix("-")
            found.add(index if letter_and_value.removeprefix(letter_and_value[:1]) else index + 1)
    return found


def carries_command_substitution(word: str, twin: str) -> bool:
    """Does bash run a command substitution inside this word?

    The masked twin keeps a `$` or a backtick exactly where bash acts on one,
    inside double quotes too, and lines up with the word character for
    character: a live backtick opens a substitution, and so does a live `$`
    the word follows with `(` (`$((...))` arithmetic included, which can hold
    a substitution of its own). A `$` or backtick inside single quotes or
    escaped is masked and opens nothing.
    """
    for index, char in enumerate(twin):
        if char == "`" or (char == "$" and word.startswith("(", index + 1)):
            return True
    return False


# An array element assignment, `x[0]=value` or `x[0]+=value`. assignment()
# reads no subscript, so command_words() takes the word for the command's
# name, but bash assigns it and runs a substitution in its value the same.
ARRAY_ELEMENT_ASSIGNMENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]*\[[^\]]*\]\+?=")


def assignment_substitution(word: str, twin: str) -> str | None:
    """The value of an assignment word when bash runs a command
    substitution in it, as a command string of its own, or None.

    `x="$(git log --output=x -1)"` reaches the scan as the one word
    `x=$(git log --output=x -1)`: the double quotes keep the `$(` from
    being split off as a nested command, so the git inside was never read,
    while bash runs it before it stores the output. The value after the
    first `=` (after `+=` too, since the `+` stands before it) is the
    substitution as bash runs it, `$(...)` or a backtick pair, so refusal()
    can read it the way it reads `echo "$(...)"`'s word. A `$` or backtick
    inside single quotes is masked in `twin` and opens nothing, so
    `x='$(git log --output=x -1)'` is a literal and is not read.
    """
    if not carries_command_substitution(word, twin):
        return None
    return word.partition("=")[2]


def name_substitution(invocation: Invocation) -> str | None:
    """The word in the command's name position, as a command string of its
    own, when bash runs a command substitution in it, or None.

    `x=("$(git log --output=x -1)")` reaches the scan as the assignment
    `x=`, a `(`, and the quoted substitution as the name of the next
    command: the double quotes keep the `$(` from being split off, and
    unlisted_program_command() reads only the words after a name, so the
    git inside was never read, while bash runs it before it fills the array
    (#958). An array element assignment read as the name is left to
    assignment_substitution(), which reads its value.
    """
    if not invocation.words or ARRAY_ELEMENT_ASSIGNMENT.match(invocation.name):
        return None
    if not carries_command_substitution(invocation.name, invocation.twins[0]):
        return None
    return invocation.name


def searcher_starts_a_program(program: str, words: list[str]) -> bool:
    """Does this searcher invocation carry an option that names a program?

    Every word is read, `--` or not: an option that takes a value can take
    `--` as that value (`rg -e -- --pre=PROG`), and then the words after it
    are still options. Reading a pattern or path past a real `--` as an
    option can only over-refuse. The program's own name is read with the
    rest; it never starts with `--`.
    """
    for word in words:
        if not word.startswith("--"):
            continue
        name = word.removeprefix("--").partition("=")[0]
        for option in SEARCHER_PROGRAM_OPTIONS[program]:
            if name == option or (program in SEARCHERS_TAKING_PREFIXES and name and option.startswith(name)):
                return True
    return False

# unlisted_program_command() reads each gated command behind a program from
# where it starts to the end of the invocation, so its work grows with the
# square of the words: 2500 repeats of `git diff HEAD` behind one program took
# 78 seconds, past Claude Code's 60-second hook timeout, and Claude Code runs
# the command when its hook times out (checked on 2.1.304), so a padded string
# reached whatever followed the padding unread. Past this many gated commands
# behind one program the invocation is refused unread (#782); no real one runs that
# many.
UNLISTED_PROGRAM_MAX_COMMANDS = 8

# That bound covers one way the reading grows, not all of them. A short-option
# cluster is read as a command string from every letter on, and each of those
# strings is read in full, so a 13 KB `true '-aaaa...cgit log y y ...'` kept
# the hook busy for more than 75 seconds and the `git diff --no-index` after
# it ran unread (#784). Rather than bound each loop that can grow, the whole
# reading gets a deadline, and a command still being read when it passes is
# refused. Every command in the tests is read in well under a second; ten
# seconds leaves a slow machine room inside the 60-second hook timeout.
REFUSAL_BUDGET_SECONDS = 10.0
_deadline: float | None = None
# The session's working directory, as the hook payload's `cwd` gives it, when
# it is outside the checkout; set by main() for typed_refusal() (#949).
_session_outside: str | None = None

# The characters that separate the words of a command string a wrapper hands
# to a shell or re-splits itself (`env -S '...'`, `watch '...'`, `flock -c
# '...'`, `find -exec sh -c '...'`): whitespace, the shell's own punctuation
# and the quotes. Splitting on all of them reads more words than the shell
# would, which can only over-refuse. See string_gated_name().
COMMAND_STRING_SEPARATORS = re.compile(r"[\s;&|()<>`'\"]+")

# xargs's own options, which stand between `xargs` and the command it runs,
# as GNU findutils parses them (`xargs --help`; tests/test_git_diff_gate.py
# holds the split against the real xargs). A short option that takes a value
# reads it from the rest of its word, or from the next word when nothing
# follows the letter, so `-n1 git` and `-n 1 git` both run git. The letters
# listed here take no value (`-0`, `-r`) or take one only in the same word
# (`-i{}`, `-l1`, `-eEOF`), which is why `-i git diff` runs git. A letter in
# neither set is read both ways -- the next word as its value, and as the
# command -- so an option this table does not know can only over-refuse.
# A long option with `=value` attached reads nothing more; alone, one that
# abbreviates only XARGS_PLAIN_LONG names reads nothing more either, and any
# other (`--max-a 1`, `--arg-file list.txt`, one xargs does not have) is read
# both ways too. See xargs_command_starts().
XARGS_FLAG_SHORT = frozenset("0oprtx")
XARGS_ATTACHED_SHORT = frozenset("eil")
XARGS_VALUED_LONG = (
    "--arg-file",
    "--delimiter",
    "--max-args",
    "--max-chars",
    "--max-procs",
    "--process-slot-var",
)
XARGS_PLAIN_LONG = (
    "--null",
    "--open-tty",
    "--interactive",
    "--no-run-if-empty",
    "--verbose",
    "--exit",
    "--show-limits",
    "--eof",
    "--replace",
    "--max-lines",
    "--help",
    "--version",
)

# The builtins whose own arguments assign, the same family
# assigned_environment() already reads every word of, by name --
# `export`, `declare -x` and `typeset -x` put a variable in every later
# command's environment; a bare `declare` or `readonly` does not export,
# but is refused with the rest all the same, the safe over-refusing
# direction assigned_environment()'s own docstring gives. Used by
# opaque_assignment_prefix() to scope a check assigned_environment() and
# runtime_assignment() cannot make by content alone: see there.
EXPORT_FAMILY = frozenset({"export", "declare", "typeset", "readonly"})

# The builtins read for an exported function or a brace list: `local` declares
# as `declare` does.
DECLARING_BUILTINS = EXPORT_FAMILY | {"local"}

# A `${...}` with no brace inside, whose braces open no brace list.
PARAMETER_BRACES = re.compile(r"\$\{[^{}]*\}")

# ShellCheck's options that take their value as the *next* word, in both
# spellings. The attached forms (`-sbash`, `--shell=bash`) need no entry:
# each is one dash-prefixed word and the operand scan steps over it with the
# other options. `--rcfile` is absent on purpose -- it only accepts the
# attached `--rcfile=FILE` form -- and so is `-C`, whose argument is optional
# and must be attached, so `shellcheck -C always` is the flag plus a file
# named `always`, which is how ShellCheck reads it too.
SHELLCHECK_VALUE_OPTIONS = frozenset(
    {
        "-i",
        "-e",
        "-f",
        "-o",
        "-P",
        "-s",
        "-S",
        "-W",
        "--include",
        "--exclude",
        "--format",
        "--enable",
        "--source-path",
        "--shell",
        "--severity",
        "--wiki-link-count",
    }
)

# The short options that consume the rest of their cluster as a value:
# SHELLCHECK_VALUE_OPTIONS' single letters, plus `-C`, whose optional value
# can only be attached. `-xa` is `-x -a`, but `-sa` is `-s a` and `-Ca` is
# `-C a`, so a cluster is read a letter at a time until one of these.
SHELLCHECK_CLUSTER_VALUE_LETTERS = frozenset("iefoPsSWC")

# The long spelling of `-a`. ShellCheck accepts any unambiguous prefix of a
# long option, and `--ch` is already unambiguous (the only other `--c` option
# is `--color`), so every prefix from `--ch` up to the whole name is the same
# option.
SHELLCHECK_CHECK_SOURCED = "--check-sourced"


# GNU env's own options this scan has to recognise in every spelling env
# itself accepts: getopt clustering for the short forms (`-iC/etc` is `-i`
# then `-C/etc` sharing one word; `-iS'...'` the same for -S) and
# unambiguous prefix abbreviation for the long forms (`--chd=/tmp/other`,
# `--split='...'`). `-C, --chdir=DIR` relocates the child before it runs;
# `-S, --split-string=S` re-splits one word into a command line of its
# own. Both reach past what an allow rule matches the same way
# GIT_EXTERNAL_DIFF does: `env -C /tmp/other git diff` reaches the
# allow-listed `git diff` and prints another repository's unstaged
# content, and `env -S'SHELLCHECK_OPTS=./.env shellcheck x'` re-splits
# a word into an assignment and a gated command word.split() never sees
# as two words. See wrapper_relocates(), env_split_string_value() and
# env_split_string_detached().
#
# `-u, --unset=NAME` is GNU env's third value-taking option; it reaches
# nothing this scan refuses on its own, but still has to end a short
# cluster's scan the way `-C` and `-S` do -- `-iuFOO -C /etc` would
# otherwise walk past its attached value and misread the `C` inside it
# for env's own -C.
ENV_VALUED_SHORT = frozenset("CSu")
WRAPPER_RELOCATION_LONG = "--chdir"
WRAPPER_SPLIT_STRING_LONG = "--split-string"
WRAPPER_UNSET_LONG = "--unset"
# `-a, --argv0=NAME` takes a value too: the name env starts its command
# under. env keeps reading its own options after it, so `env -a name -i`
# still empties the environment. See env_empties_or_unsets().
WRAPPER_ARGV0_LONG = "--argv0"
WRAPPER_IGNORE_ENVIRONMENT_LONG = "--ignore-environment"

# The variables `.claude/settings.json` puts in every Bash call to make git
# refuse a planted bare repository (safe.bareRepository=explicit, #866), as
# an fnmatch pattern. Assigning one is refused with REFUSED_ENVIRONMENT's
# GIT_CONFIG* row; *removing* one undoes the setting just as completely --
# without GIT_CONFIG_COUNT git reads no environment configuration at all
# and falls back to safe.bareRepository=all -- so the commands that take
# them out of a child's environment are refused too (#885). See
# removed_settings_environment().
SETTINGS_ENVIRONMENT = "GIT_CONFIG*"

# The builtins that take a variable out of the environment of every later
# command: `unset NAME`, `export -n NAME`, and `declare +x NAME` /
# `typeset +x NAME`, which keep the variable but stop exporting it.
UNEXPORT_FAMILY = frozenset({"declare", "typeset"})

# The builtins that assign a variable named as an operand rather than as a
# NAME=value word: `read NAME`, `mapfile`/`readarray NAME`, `printf -v NAME`,
# the name of a `for`/`select` loop, `getopts OPTSTRING NAME` and
# `wait -p NAME`, also in the text an `eval` runs. When the
# name is one bash already exports (HOME, PATH, the GIT_CONFIG_* settings
# env), the new value reaches every later command, git included, exactly as
# `HOME=planted;` does. See builtin_assigned_environment().
OPERAND_ASSIGNERS = frozenset({"read", "mapfile", "readarray"})
LOOP_ASSIGNERS = frozenset({"for", "select"})
# How many evals deep evaluated_commands() reads before it refuses the
# command. Each level reads the rest of the text again, and Python stops a
# long enough chain with a RecursionError, which exits 1 and lets the
# command run.
EVAL_DEPTH_LIMIT = 8
# The reserved words bash reads before a command in the same segment, so
# `if cd /tmp`, `then unset GIT_CONFIG_COUNT` and `while read -r HOME` are
# read as the command after the word. command_words() steps over them.
# `coproc` starts its command in the background with the redirections
# written on it, so `coproc git diff HEAD >.env` truncates the file as the
# plain form does (#1021); a NAME after it is stepped over too when a
# compound command follows (coproc_name()).
LEADING_RESERVED_WORDS = frozenset(
    {"!", "if", "elif", "then", "else", "while", "until", "do", "{", "coproc"}
)

# A variable name as bash's arithmetic reads one: `(( PATH = 1 ))` and
# `$(( HOME = 1 ))` assign the name with no NAME=value word when the
# operator stands apart from it. See arithmetic_named_environment().
ARITHMETIC_NAME = re.compile(r"(?<![A-Za-z0-9_])[A-Za-z_][A-Za-z0-9_]*")
# An arithmetic expansion inside one word, as it is left when a double
# quote keeps the word whole (`: "$(( PATH = 1 ))"`).
WORD_ARITHMETIC = re.compile(r"\$\(\((.*)\)\)", re.DOTALL)
# The parameter a `${...}` expansion opens with: a name, a positional or
# special parameter, with a length or indirection mark before it. A
# subscript may follow, and what stands after that decides whether the
# expansion is a substring, `${x:offset:length}`. bash reads the subscript,
# the offset and the length as arithmetic (#977). See arithmetic_operands().
EXPANSION_PARAMETER = re.compile(r"[#!]?(?:[A-Za-z_][A-Za-z0-9_]*|[0-9]+|[@*#?$!-])")
# Where an array subscript can open in an assignment: `name[` at the start of
# a word, or a bare `[` there, as in `a=([i]=x)`. Read on the
# mask_quotes() copy, so a quoted one is not.
SUBSCRIPT_OPENING = re.compile(r"(?<![^\s;&|()<>`])(?:[A-Za-z_][A-Za-z0-9_]*)?\[")
# A builtin's operand that names an array element, and its subscript.
SUBSCRIPTED_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*\[(.*)\]", re.DOTALL)
# The builtins that evaluate the subscript of any operand naming an element,
# quoted or not, and those that do so only for the operand of -v.
SUBSCRIPT_OPERAND_BUILTINS = frozenset({"declare", "typeset", "local", "read", "unset"})
SUBSCRIPT_V_BUILTINS = frozenset({"printf", "test", "["})
# The name a `${name=value}` or `${name:=value}` expansion assigns, up to the
# subscript or operator after it. A `${!name=value}` assigns the variable that
# name holds the name of, not name itself, and `${#name}` assigns nothing, so
# neither matches. See default_named_environment().
DEFAULTED_NAME = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)")
# The operators after `${name:` that make it a default, assignment,
# alternative or error expansion rather than a substring.
NOT_SUBSTRING = frozenset({"-", "=", "+", "?"})
# A variable a `$NAME`, `${NAME`, `${#NAME` or `${!NAME` expansion reads.
# bash replaces it with its value before any arithmetic runs, so the name
# itself is never assigned there and is dropped before a word's names are
# tested. See arithmetic_names().
EXPANDED_NAME = re.compile(r"\$\{?[#!]?[A-Za-z_][A-Za-z0-9_]*")
# The `[[ ]]` operators that read both their operands as arithmetic, so
# `[[ x=HOME=1 -eq 1 ]]` assigns HOME (#979).
ARITHMETIC_COMPARISONS = frozenset({"-eq", "-ne", "-lt", "-le", "-gt", "-ge"})
# The builtins that give a variable an attribute. With -i (integer) every
# later assignment to it is arithmetic, so `declare -i n; n=HOME=1` assigns
# HOME; with -n (nameref) assigning it assigns the variable it names, so
# `declare -n r=HOME; r=/tmp` does too (#977). See attribute_option().
ATTRIBUTE_DECLARERS = frozenset({"declare", "typeset", "local"})
# The `{name}` word of bash's descriptor-variable redirection, which opens a
# descriptor and assigns its number to name: `exec {fd}>/dev/null` sets
# fd=10. It starts a word, is unquoted, and stands right before the
# operator; every operator bash takes there (`>`, `>>`, `<`, `<>`, `>|`,
# `>&`, `<<`, `<<<`) opens with `<` or `>`. Read on the mask_quotes() copy,
# so a quoted one, which bash takes as a plain word, is not (#990). bash
# takes an array element there too, `{name[subscript]}`, so this matches up
# to the name and descriptor_named_environment() reads what follows.
DESCRIPTOR_VARIABLE = re.compile(r"(?<![^\s;&|()<>`])\{([A-Za-z_][A-Za-z0-9_]*)")


# Both of bash's assignment operators, longest first. `+=` appends, and
# appending to a variable that is not set creates it, so `SHELLCHECK_OPTS+=x`
# reaches the command's environment exactly as `=` does (review on #425).
ASSIGNMENT_OPERATORS = ("+=", "=")

# The file shapes `.claude/settings.json` denies the Read tool, as basename
# patterns. Staying inside the checkout is not enough on its own: `cosign.key`
# and a `.env` live there, and they are the files those rules exist for. The
# match is on the basename wherever the file sits, which is wider than
# `Read(./cosign.key)`; a `cosign.key` one directory down is the same secret.
# tests/test_git_diff_gate.py derives this list from the settings file, so a
# `Read(...)` rule added there fails until it is listed here.
DENIED_READ_SHAPES = (
    "cosign.key",
    ".env",
    ".env.*",
    "*.pem",
    "id_rsa",
    "id_ed25519",
)

# The characters that make bash expand a word into filenames. For a shellcheck
# or just operand the glob is expanded here rather than refused: this
# repository's own lint command ends in `tests/e2e/*.sh`, and refusing it
# would mean the check CONTRIBUTING.md and the pull-request template both
# name could not be run. For a git word it is refused (git_expanding_glob()),
# since the file it names can be spelled as an option. Python's glob reads
# `*`, `?` and `[...]` the way bash does with its default options -- no
# `dotglob`, no `globstar`, no `extglob` -- so the files it names are the
# words bash would hand ShellCheck.
GLOB = frozenset("*?[")


VERB_PREFIXES = ("$(", "(", "`", "<(", ">(")

# Process substitution. bash replaces `<(command)` and `>(command)` with a
# `/dev/fd/N` path before git runs, so `git diff <(true) ./cosign.key` hands
# git an operand outside the checkout that neither starts with `/` nor
# carries a `..`, and git diff implies --no-index and prints the key beside
# it. shlex breaks the word at the `(`, emitting `<(` as a token of its own,
# and the `)` that closes it is read as the end of the command, so an operand
# after the substitution (`git diff <(true) /etc/passwd`) is not even in the
# segment unsafe_operand() reads. A word that opens either way is refused in
# any git invocation; the segment it lands in is the one being checked.
PROCESS_SUBSTITUTION = ("<(", ">(")

# The characters that make bash rebuild a word before git runs: `$` opens a
# parameter (`$VAR`, `${VAR}`), a command substitution (`$(...)`) or an
# ANSI-C escape (`$'\x74'`), and a backtick opens the older substitution.
# The gate reads words as typed and cannot see what any of them becomes, and
# each can spell a refused argument out of pieces that are not refused --
# `$(echo /dev/null)`, `--outpu$'\x74'=`. A word carrying either is refused
# where bash would read it: unquoted, or inside double quotes, which quote
# neither. Single quotes and a backslash do, so `--format='%h $x'` passes.
# See expands_at_runtime().
EXPANSION = frozenset("$`")

# The shape of every brace expansion bash performs: a `{`, then a `,` or a
# `..` somewhere after it, then a `}` somewhere after that. See
# brace_would_expand().
EXPANDING_BRACE = re.compile(r"\{.*(?:,|\.\.).*\}", re.DOTALL)

# A redirection operator as shlex hands it back: `punctuation_chars` glues a
# run of `<>&|` into one token, so `>`, `>>`, `>|`, `&>`, `&>>`, `>&`, `<`,
# `<<`, `<<<`, `<&` and `<>` each arrive whole, and the descriptor of `2>err`
# arrives as the token `2` before it. `|` and `&&` carry neither angle
# bracket and stay the separators they are; `<(` and `>(` carry a `(` and
# are the process substitutions handled above. See redirection_writes_a_path().
REDIRECTION = re.compile(r"^[<>&|]*[<>][<>&|]*$")

# The descriptor bash reads off the front of a redirection when the token
# before the operator has this shape: the digits of `2>err`, or the `{name}`
# of `{fd}>file`, which allocates a descriptor into a variable. shlex splits
# either off as a token of its own.
DESCRIPTOR = re.compile(r"^(?:[0-9]+|\{[A-Za-z_][A-Za-z0-9_]*\})$")

# A run of shell punctuation as shlex hands it back, and the pieces bash
# reads it as. `punctuation_chars` glues every adjacent `();<>|&` into one
# token, so `echo x;(git diff)` arrives with `;(` as a word and `x=$(git
# diff);echo` with `);`. Neither is a separator to is_operator() nor a `(`
# or `)` to segments(), so the first hid its git from the scan altogether
# and the second ran the outer command into the inner one. Each paren is
# a token of its own to bash, except the `<(` and `>(` of a process
# substitution, which stay whole so the prefix test above still sees them;
# what is left between parens (`;`, `&&`, `>`) is the operator it was.
# See punctuation_pieces().
PUNCTUATION = frozenset("();<>|&")


def refused_long(token: str) -> bool:
    """Is this token a long option that reaches outside the index?

    `--` is the operand separator, not an option, and its empty name would
    otherwise prefix-match everything.
    """
    if not token.startswith("--") or token == "--":
        return False
    name = token[2:].split("=", 1)[0]
    if not name:
        return False
    return any(name == refused or refused.startswith(name) for refused in REFUSED_LONG)


def refused_short(token: str) -> bool:
    """Does this token carry a refused short option, alone or in a cluster?

    Only the letters up to and including the first value-taking one are
    options; the rest of the word is that option's value. Matching the start
    of the token alone would pass `-aOorder`, which git reads exactly as
    `-O order` with `-a` in front.
    """
    if not token.startswith("-") or token.startswith("--"):
        return False
    for letter in token[1:]:
        if letter in REFUSED_SHORT:
            return True
        if letter in VALUED_SHORT:
            return False
    return False


# `git difftool` runs a program of the caller's choosing with -x/--extcmd:
# git documents that it runs `<command> $LOCAL $REMOTE` through the shell.
# The subcommand starts with `diff`, so the `git diff:*` allow row covers it
# the way it covers `git diff-tree`, and `git difftool -y -x 'cat cosign.key
# #' HEAD~1` would run with no prompt. Scoped to difftool: `git cherry-pick
# -x` is an ordinary option that runs nothing.
DIFFTOOL_COMMAND_LONG = "extcmd"
DIFFTOOL_COMMAND_SHORT = "x"
# difftool's own short options that take a value; `-t` names a configured tool.
DIFFTOOL_VALUED_SHORT = frozenset("t")


def difftool_runs_command(token: str) -> bool:
    """Does this difftool argument hand it a command to run?

    `--extcmd`, any abbreviation git resolves to it (`--ext`, `--e`), or `-x`
    alone or anywhere in a cluster up to the first value-taking letter
    (`-yx cmd`, `-xcmd`). A walk that meets a letter git diff reads a value
    for stops there too, as refused_short() does, so `-U3x` is not read as
    -x; refusing more than that could only over-refuse.
    """
    if token.startswith("--"):
        name = token.removeprefix("--").partition("=")[0]
        return bool(name) and DIFFTOOL_COMMAND_LONG.startswith(name)
    if not token.startswith("-"):
        return False
    for letter in token.removeprefix("-"):
        if letter == DIFFTOOL_COMMAND_SHORT:
            return True
        if letter in DIFFTOOL_VALUED_SHORT or letter in VALUED_SHORT:
            return False
    return False


def brace_would_expand(token: str) -> bool:
    """Does bash brace-expand this token before git ever sees it?

    shlex does no brace expansion, so `--outpu{t,t}=/tmp/x` reaches this hook
    as one word while bash hands git two: `--output=/tmp/x --output=/tmp/x`.
    Every refused spelling can be reassembled this way -- `--no-inde{x,x}`,
    `-aO{,}order`, `{/etc/passwd,x}` -- so the word the gate reads matches none
    of the tests above while the words git runs do. Such a word is refused
    rather than expanded: modelling bash's expansion in full (nesting,
    `{1..9}` sequences, quoting) is where the next hole hides.

    Not every brace, though. Bash expands a brace only when a comma or a `..`
    range sits inside it, and leaves any other brace as a literal -- which is
    what git's own `@{...}` revision syntax relies on: `HEAD@{1}`,
    `main@{upstream}`, `@{-1}`, `@{2.days.ago}`. Those reach git as typed and
    touch none of the arguments this hook refuses, so refusing them blocked the
    ordinary diff against the previous commit for nothing. A `{` that never
    closes is a literal to bash as well, and passes.

    The test is deliberately cruder than bash's: a `{`, then a `,` or a `..`
    anywhere after it, then a `}` anywhere after that. No nesting or matching
    is tracked. A depth counter that closed a brace at the first `}` missed
    the comma in `{--src-prefix=x},--no-index}`, which bash expands to
    `--src-prefix=x}` and `--no-index` because it pairs the `{` with the
    *last* `}` it can; every refinement toward bash's real rule is a chance
    to disagree with it in some other direction. Over-refusing is the safe
    direction: `HEAD@{2}..HEAD@{1}` is refused too, though bash would leave
    it alone, and the refusal says to write `HEAD~2..HEAD~1`. `${VAR}` is
    refused as a runtime-built argument this hook cannot inspect; the `$`
    in it is refused by expands_at_runtime() as well, the same answer by
    another route.

    The token is bash's word with the quote marks removed, which is what
    shlex hands back. Removing quotes never removes a brace, a comma or a
    dot, so a quoted comma (`{a",",b}`) or a quoted operator (`{a';',b}`) --
    both of which bash still expands -- cannot hide the shape; a fully
    quoted `"{a,b}"`, which bash leaves alone, is refused as the price.
    """
    return "${" in token or EXPANDING_BRACE.search(token) is not None


def redirection_writes_a_path(operator: str, target: str) -> bool:
    """Does this redirection make the shell open `target` for writing?

    Every operator with a `>` in it does -- `>`, `>>`, `>|`, `&>`, `&>>`,
    and `<>`, which opens read-write and creates the file -- and so does
    `>&` when its target is a path (`>&file` is bash's older `&>file`). The
    exception is a target that names a descriptor: `>&1`, `2>&1` and `>&-`
    duplicate or close a descriptor and touch no path. `<`, `<<`, `<<<` and
    `<&` open nothing for writing. `2>&file` is an ambiguous redirect to bash
    and writes nothing, and is refused anyway: the rule is the operator and
    the target's shape, not a model of bash's error paths.
    """
    if ">" not in operator:
        return False
    if operator.endswith("&") and (target.isdigit() or target == "-"):
        return False
    return True


def expands_at_runtime(twin: str) -> bool:
    """Does bash rebuild this word before git sees it?

    `twin` is the word's masked copy from mask_quotes(): every character
    bash takes literally is a `Q`, and a `$` or a backtick survives only
    where bash would act on it. So `$G`, `$(...)`, `` `...` `` and the `$`
    of `$'\\x74'` are all found, while `'%h $x'`, `\\$x` and `"\\$x"` are
    not. The token itself is no use here: shlex hands back the same `$x`
    for `'$x'` and `$x`.

    A `$` that bash leaves alone -- one that ends the word, or sits before
    a character that opens nothing -- is refused with the rest; the gate
    reads words as typed, and the price of that is naming the literal
    through single quotes.
    """
    return any(char in twin for char in EXPANSION)


RUNTIME_ASSIGNMENT_NAME = re.compile(r"\A[A-Za-z_][A-Za-z0-9_]*\+?\Z")


def prefix_reaches_refused_environment(prefix: str) -> bool:
    """Could `prefix` -- the known, unexpanded start of a variable name --
    still grow into one of REFUSED_ENVIRONMENT's names?

    runtime_assignment() reads a name only up to the point bash would
    rebuild it further, so `prefix` is not necessarily the whole name --
    what follows the live `$` or backtick could still be more identifier
    characters ahead of the `=`. Both directions of startswith() are
    tested against each pattern's own prefix (its trailing `*` stripped,
    for GIT_CONFIG*'s sake): `prefix` may be a name walked only part of
    the way towards a pattern (`GIT_EXTE`, headed for
    `GIT_EXTERNAL_DIFF`), or already longer than a pattern's fixed stem
    (`GIT_CONFIG_KEY_0`, past `GIT_CONFIG`'s own `*`).

    Without this, runtime_assignment() refused every identifier this
    shape could ever put in front of a live `$` or backtick, whatever it
    was -- `gh release create v$TAG` carries none of the primitives this
    hook exists to catch, and `v` is not the start of any name in
    REFUSED_ENVIRONMENT, but the word was refused all the same, since the
    scan never asked whether the name it could not fully read was one of
    the ones that matter.
    """
    name = prefix.rstrip("+")
    for pattern, _ in REFUSED_ENVIRONMENT:
        stem = pattern.rstrip("*")
        if name.startswith(stem) or stem.startswith(name):
            return True
    return False


def runtime_assignment(token: str, twin: str) -> bool:
    """Does this word concatenate a plain variable name onto a live `$` or
    backtick that bash expands before assigned_environment() ever reads it,
    where the name it plausibly continues into is one REFUSED_ENVIRONMENT
    covers?

    `export GIT_EXTERNAL_DIFF$'=./evil'` is one word to bash -- an
    unquoted bareword and an ANSI-C-quoted string concatenate with nothing
    between them -- and it assigns exactly what `export
    GIT_EXTERNAL_DIFF=./evil` does once the quote expands. Read as typed,
    the token still carries a literal `=` (shlex only strips the quote
    marks, and single quotes pass their contents through unchanged), but
    it sits right after the `$`, so assigned_name()'s partition on the
    first `=` returns `GIT_EXTERNAL_DIFF$` -- a name carrying a live `$`
    that matches no REFUSED_ENVIRONMENT pattern.

    The test is the word up to its first live expansion character (found
    in `twin`, built by mask_quotes_stripped() so its indices line up
    with `token`'s own: a `$` or backtick that survives it is one bash
    acts on): if that prefix alone is already a plain bash identifier --
    `GIT_EXTERNAL_DIFF`, optionally with a trailing `+` -- *and* it could
    still grow into one of REFUSED_ENVIRONMENT's names
    (prefix_reaches_refused_environment()), the word plausibly continues
    into a variable name this scan cannot read past the expansion, and it
    is refused rather than partitioned on whatever `=` happens to follow.
    `x=$(git log -1)` does not match: its `$` sits after the `=` this scan
    already read `x` off of, not before it, so the assigned name is the
    literal `x` regardless of what the substitution's value becomes.
    `--outpu$'\\x74'=cosign.pub` does not match either: `--outpu` is not a
    bash identifier, so this is left to the git-argument scan that already
    refuses it by a different route. `gh release create v$TAG` does not
    match a third way: `v` is a bash identifier, but reaches no name this
    scan has to assume dangerous, and is left alone.
    """
    for index, char in enumerate(token):
        if char in EXPANSION and index < len(twin) and twin[index] == char:
            prefix = token[:index]
            return bool(
                RUNTIME_ASSIGNMENT_NAME.match(prefix)
                and prefix_reaches_refused_environment(prefix)
            )
    return False


def opaque_assignment_prefix(word: str, twin: str) -> bool:
    """Does this word of an export-family command open with a live `$` or
    backtick, so nothing about the name it assigns can be read at all?

    runtime_assignment() and prefix_reaches_refused_environment() decide a
    live expansion by testing the *known* prefix ahead of it against
    REFUSED_ENVIRONMENT's own names, and an empty prefix trivially
    satisfies every one of them (every name starts with the empty
    string) -- refusing on content alone here would refuse `curl
    "$URL=1"` exactly as it refuses `export $'GIT_EXTERNAL_DIFF=./evil'`,
    since both words are, as far as their own characters go, a live `$`
    with an `=` somewhere after it and nothing else to go on. The two are
    only told apart by where the word stands: `curl`'s argument is not
    read as an assignment by anything, while every word after
    export/declare/typeset/readonly's own name is -- assigned_environment()
    already tests all of them by content, and this is the one shape
    content cannot decide, so the caller passes only those words in (see
    its use in refusal()).

    `export $'GIT_EXTERNAL_DIFF=./evil'` is one word to bash, an ANSI-C
    quote with nothing before the `$` to concatenate onto, and it exports
    exactly what `export GIT_EXTERNAL_DIFF=./evil` does; unlike a bare
    leading assignment (`NAME=value cmd`), which bash's parser only
    recognises when the word carries no quote or expansion character at
    all -- confirmed against bash directly, `$'GIT_FOO=bar' env` and
    `'GIT_FOO=bar' env` both fail as "command not found" -- export and its
    family read their own arguments as NAME=value only *after* every
    expansion has already run, so a live character at the very front
    reaches a name this scan can never read, however it turns out.
    """
    return bool(word[:1] and word[0] in EXPANSION and twin[:1] == word[:1])


def unsafe_operand(token: str) -> bool:
    """A path that leaves the checkout, spelled without needing `--no-index`.

    `git diff a b` run outside a repository implies `--no-index`, so an
    operand is the second way to name a file the index does not hold. A `..`
    *path component* is the test: `HEAD..main` is a revision range and carries
    no `/`, so it is left alone.
    """
    if token.startswith("-"):
        return False
    if token.startswith("/") or token.startswith("~"):
        return True
    return ".." in token.split("/")


def mask_quotes(command: str) -> str:
    """The command with every quoted or escaped character replaced by `Q`.

    shlex removes the quotes as it splits, so the `;` of `git diff ';' >out`
    arrives as the same token as the `;` of `git diff; >out`, and a split
    that read it as a separator put the redirection in a segment with no
    git in it while bash handed git a literal `;` and truncated the file
    (review on #414). The masked copy keeps every quoted region the same
    length and free of shell syntax, so splitting it with the same lexer
    gives one token per real token, and a token that is a separator in
    the masked copy is one bash would honour; a quoted one is not.

    Double quotes are the exception for two characters: bash still opens a
    substitution at a `$` or a backtick inside them, so those two are kept
    where a double quote encloses them and expands_at_runtime() can read
    the twin for what bash would rebuild. Neither is a separator or a
    quote to the lexer, so the token count is unchanged; a `(` after the
    `$` is still masked, so `"$(x)"` opens no nested segment. An escaped
    `\\$` is a literal inside double quotes as out of them, and is masked.
    """
    masked: list[str] = []
    quote = ""
    escaped = False
    for char in command:
        if escaped:
            escaped = False
            masked.append("Q")
        elif quote:
            if char == quote:
                quote = ""
                masked.append("Q")
            elif quote == '"' and char == "\\":
                escaped = True
                masked.append("Q")
            elif quote == '"' and char in EXPANSION:
                masked.append(char)
            else:
                masked.append("Q")
        elif char == "\\":
            escaped = True
            masked.append("Q")
        elif char in "'\"":
            quote = char
            masked.append("Q")
        else:
            masked.append(char)
    return "".join(masked)


def mask_quotes_stripped(command: str) -> str:
    """Like mask_quotes(), but with the quote mark itself and a real
    escaping backslash dropped rather than masked, so tokenizing the result
    lines up character for character with tokenize(command)'s own tokens.

    mask_quotes() keeps every quoted region the same *length* as the
    original command -- that is what extglob_flattened() needs, to index the
    masked and the real copy together -- and gets it by masking the quote
    mark to a `Q` rather than dropping it the way shlex's own quote removal
    does. A membership test never notices the difference (expands_at_runtime()
    only asks whether a live `$` or backtick is anywhere in the twin), but a
    test that walks token and twin at the *same index* does: runtime_assignment()
    matches a plain identifier against the live `$` or backtick that follows
    it, and a twin padded with an extra `Q` per quote mark drifts out of
    alignment with the real token from the first quoted character on.
    `'GIT_EXTERNAL_DIFF'$'=./evil'` is bash's `GIT_EXTERNAL_DIFF=./evil` once
    the quotes are gone -- the `$` sits at index 17 of the 25-character real
    token -- but mask_quotes()'s twin puts it at index 19, behind the two
    `Q`s standing in for the quote marks mask_quotes() keeps and shlex does
    not, so the character at the real `$`'s index reads as `Q` and the word
    passed as clear of every REFUSED_ENVIRONMENT name.

    Two shapes need more than dropping the mark to line up right:

    An empty pair (`''`, `""`) loses every character of itself either way,
    and when it is the *whole word* -- `<<<''`'s here-string target -- that
    costs something rather than fixing it: nothing is left in the masked
    copy to mark that a word stood there, so tokenizing it returns one
    *fewer* token than tokenize(command) does and the two cannot be zipped
    together. A quote character immediately followed by its own match, at
    the start and the end of a word (the character before it is absent,
    whitespace or punctuation, and so is the character after its close),
    gets one placeholder `Q` instead of zero characters -- nothing walks
    past index 0 of an empty real token, so its length never has to match
    the placeholder's. Elsewhere in a word an empty pair contributes
    nothing, matching shlex exactly: `'GIT_EXTERNAL_DIFF'''$'=./evil'` is
    still `GIT_EXTERNAL_DIFF=./evil` at both the real and the masked
    length, since the embedded `''` is not what holds the word together.

    A backslash inside double quotes is only shlex's escape character in
    front of the quote mark or another backslash (posix shlex's
    `escapedquotes` is `"` alone); in front of anything else -- `$`, a
    backtick, an ordinary letter -- it is kept as a literal character of
    the word and the character after it is read normally, exactly as
    `"a\\zb"` reaches shlex as the four characters `a\\zb` rather than
    three. mask_quotes() does not need this distinction: either reading
    costs the same one `Q` per character against the original command's
    own length. This one does, since dropping a backslash shlex keeps is
    the same one-character skew a dropped quote mark caused.
    """
    masked: list[str] = []
    quote = ""
    escaped = False
    index = 0
    length = len(command)
    boundary = " \t\n" + "".join(PUNCTUATION)
    while index < length:
        char = command[index]
        if escaped:
            escaped = False
            masked.append("Q")
        elif quote:
            if char == quote:
                quote = ""
            elif quote == '"' and char == "\\" and index + 1 < length and command[index + 1] in ('"', "\\"):
                # shlex's own escapedquotes rule: it drops this backslash
                # and keeps only the quote mark or the second backslash,
                # one character for the pair.
                escaped = True
            elif quote == '"' and char == "\\" and index + 1 < length and command[index + 1] in EXPANSION:
                # Outside shlex's own rule -- posix shlex only special-cases
                # \" and \\ inside double quotes, so `"a\$b"` reaches shlex
                # as the four characters a\$b, backslash kept -- but bash's
                # wider double-quote escape set (\$, \`, \", \\, backslash-
                # newline) still neutralizes the character after it: git
                # receives the literal text $x for `"\$x"`, not a variable
                # bash expands. Both characters are masked, which is what
                # keeps shlex's own two-character length here, and the one
                # that would otherwise stay live loses the exemption.
                masked.append("Q")
                masked.append("Q")
                index += 2
                continue
            elif quote == '"' and char in EXPANSION:
                masked.append(char)
            else:
                masked.append("Q")
        elif char == "\\":
            escaped = True
        elif char in "'\"":
            if index + 1 < length and command[index + 1] == char:
                before = command[index - 1] if index > 0 else ""
                after = command[index + 2] if index + 2 < length else ""
                if (not before or before in boundary) and (not after or after in boundary):
                    masked.append("Q")
                index += 2
                continue
            quote = char
        else:
            masked.append(char)
        index += 1
    return "".join(masked)


# A line drop_quoted_heredoc_bodies() can read without a quote tracker: plain
# words, single `<`/`>` redirections and separators, and nothing bash could
# read as the start of a quote, an expansion, a comment, a grouping or an
# arithmetic context -- each of which can change whether a later `<<` opens a
# here-document at all.
_SIMPLE_LINE_CHARS = r"[A-Za-z0-9_./:=@%+,~ \t<>|&;-]"
_SIMPLE_LINE = re.compile(rf"{_SIMPLE_LINE_CHARS}*")
_QUOTED_HEREDOC_LINE = re.compile(
    rf"(?P<pre>{_SIMPLE_LINE_CHARS}*?)<<(?P<strip_tabs>-?)[ \t]*"
    r"""(?:'(?P<single>\w+)'|"(?P<double>\w+)"|\\(?P<escaped>\w+))"""
    # The delimiter is the whole word, not its quoted part: bash reads
    # `<<'EOF'x` as the delimiter `EOFx`. So the word must end right after
    # the quote -- at the end of the line, a blank or an operator character.
    rf"(?P<post>(?:[ \t;&|<>]{_SIMPLE_LINE_CHARS}*)?)"
)


def cut_quoted_heredocs(command: str) -> tuple[str, list[str]]:
    """The command with the body of each quoted-delimiter here-document cut,
    and the bodies cut, in order, for shell_fed_refusal().

    A here-document whose delimiter is quoted (`<<'EOF'`, `<<"EOF"`,
    `<<\\EOF`) is inert to bash: no expansion, no substitution, no word
    splitting -- the body is bytes on the command's standard input. shlex
    has no idea of here-documents and lexes the body as more shell, so an
    apostrophe in the prose of a commit message or a note left the whole
    command unparseable and refused (#537). Cutting the body, with its
    terminator line, leaves the `<<'EOF'` operator and delimiter for the
    lexer, which reads them as the input redirection they are.

    Only the plainest shape is cut. Every line up to and including the
    operator's must be _SIMPLE_LINE, apart from the operator itself, and the
    operator line must hold exactly one `<<` that is not a here-string's
    `<<<`. A quote, `$`, backtick, backslash, `#`, paren, brace or bracket
    before it is where bash could read that `<<` as something else -- inside
    a string, after a comment, as arithmetic's shift in `(( 1 <<'X' ))` --
    and then run the lines this would cut; so on the first line that is not
    plain, cutting stops and the rest is lexed as before. An unquoted
    delimiter is never cut: bash expands `$(...)` in that body. Nor is a
    body with no terminator line, nor a delimiter with anything but a blank
    or an operator after its quote: `<<'EOF'x` ends at the line `EOFx`, not
    `EOF`, and cutting to `EOF` would hide the lines bash runs in between.
    """
    lines = command.split("\n")
    kept: list[str] = []
    bodies: list[str] = []
    index = 0
    while index < len(lines):
        line = lines[index]
        match = _QUOTED_HEREDOC_LINE.fullmatch(line)
        if (
            match is not None
            and "<<" not in match.group("pre") + match.group("post")
            and not match.group("pre").endswith(("<", ">"))
        ):
            delimiter = match.group("single") or match.group("double") or match.group("escaped")
            end = next(
                (
                    later
                    for later in range(index + 1, len(lines))
                    if (lines[later].lstrip("\t") if match.group("strip_tabs") else lines[later]) == delimiter
                ),
                None,
            )
            if end is not None:
                kept.append(line)
                bodies.append("\n".join(lines[index + 1 : end]))
                index = end + 1
                continue
        if "<<" in line or not _SIMPLE_LINE.fullmatch(line):
            kept.extend(lines[index:])
            break
        kept.append(line)
        index += 1
    return "\n".join(kept), bodies


def drop_quoted_heredoc_bodies(command: str) -> str:
    """The command without the here-document bodies cut_quoted_heredocs() cuts."""
    return cut_quoted_heredocs(command)[0]


# An unquoted here-document operator and its delimiter word: `<<` or `<<-`
# that is not a here-string's `<<<`, then a word with no quote mark or
# backslash in it, which is the line that ends the body. The word ends where
# bash ends it, at a blank, an operator character or the end of the line.
_UNQUOTED_HEREDOC_OPERATOR = re.compile(
    r"(?<!<)<<(?P<strip_tabs>-?)(?!<)[ \t]*(?P<word>[\w.@%+,:=/~-]+)(?=[ \t;&|<>()]|$)"
)


def heredoc_body_quote(command: str) -> str | None:
    """A line of an unquoted here-document body this scan would misread, or
    None.

    Bash reads a here-document's body as text: a quote mark there opens no
    quote and a `#` starts no comment, while with an unquoted delimiter the
    body's `$(...)` still runs. drop_quoted_heredoc_bodies() cuts no
    unquoted body, so each reaches the lexer as more shell. Two apostrophes
    in two bodies (`cat <<EOF`, `it's`, `EOF`, a refused command, then a
    second such here-document) became one quoted word that hid the command
    between them, and a `# $(git diff --output=x)` body line was dropped as
    a comment while bash ran the substitution (#914). A body that holds a
    `'`, `"` or `#` is reported here so the command is refused rather than
    guessed at. Run it on what
    drop_quoted_heredoc_bodies() returns. A `<<` this does not read as a
    here-document only adds a refusal, and a body with no terminator line
    runs to the end of the command, as it does in bash.
    """
    lines = command.split("\n")
    for number, line in enumerate(lines):
        for match in _UNQUOTED_HEREDOC_OPERATOR.finditer(line):
            delimiter = match.group("word")
            for body in lines[number + 1 :]:
                if (body.lstrip("\t") if match.group("strip_tabs") else body) == delimiter:
                    break
                if any(char in body for char in "'\"#"):
                    return body
    return None


def join_continuations(command: str) -> str:
    """The command with every backslash-newline removed the way bash removes
    it, before any word is read.

    Bash drops an unquoted `\\<newline>` pair, and one inside double quotes,
    as it reads the line -- before tokenizing, before brace or pathname
    expansion -- so `podman images --cpu-pro\\<newline>file x` is the profile
    option to podman and `@\\<newline>(x)` is the extglob `@(x)`, while shlex
    keeps the newline inside the word and every check downstream sees a
    spelling bash never runs (review on #481). Inside single quotes the pair
    is two literal characters and stays. The quote state is walked here
    rather than read off mask_quotes(), which masks the pair to `QQ` in every
    quoting and cannot tell single from double.
    """
    kept: list[str] = []
    quote = ""
    index = 0
    length = len(command)
    while index < length:
        char = command[index]
        if quote == "'":
            if char == "'":
                quote = ""
            kept.append(char)
            index += 1
            continue
        if char == "\\" and index + 1 < length:
            if command[index + 1] == "\n":
                index += 2
                continue
            kept.append(char)
            kept.append(command[index + 1])
            index += 2
            continue
        if quote == '"':
            if char == '"':
                quote = ""
        elif char in "'\"":
            quote = char
        kept.append(char)
        index += 1
    return "".join(kept)


def strip_comments(command: str) -> str:
    """The command with every shell comment removed.

    A `#` that begins a word after whitespace (or the start of the string)
    starts a comment bash drops through the end of the line, so `shellcheck
    contrib/aib # output > file` opens nothing and must not be refused for
    the `>` in the comment (#420). tokenize() is then handed a string with no
    comment in it, and its `commenters = ""` still holds for the `#` this
    leaves in place: one inside a word (`HEAD^#x`), which is a character of
    the word, and one straight after an operator (`;#`), which is kept as a
    word and can only over-refuse.

    The text of a comment is never read as shell. An apostrophe in `# don't`
    opens no quote and a backslash at its end joins no line, so the quotes
    are walked here, outside the comments only. Spans found on a copy whose
    quotes were masked first ran the quote an apostrophe opened to the end of
    the string, the newline that ends the comment with it, and every later
    line was dropped as comment. For the same reason this runs before
    join_continuations(): the backslash-newline pair it removes later is
    stepped over here, and is no character of its own when asking whether a
    `#` begins a word.
    """
    kept: list[str] = []
    quote = ""
    previous = ""
    backtick = False
    braces = 0
    index = 0
    while index < len(command):
        char = command[index]
        if (
            not quote
            and not backtick
            and not braces
            and char == "#"
            and previous in ("", " ", "\t", "\n")
        ):
            end = command.find("\n", index)
            index = len(command) if end == -1 else end
            continue
        if char == "\\" and quote != "'" and index + 1 < len(command):
            kept.append(command[index : index + 2])
            if command[index + 1] != "\n":
                previous = "\\"
            index += 2
            continue
        if quote:
            if char == quote[-1]:
                quote = ""
        elif char in "'\"":
            # `$'...'` ends at the first `'` no backslash stands before; the
            # `$` of `$$'...'` is the shell's pid and the quote is a plain one.
            quote = "$'" if char == "'" and previous == "$" else char
        elif char == "`":
            backtick = not backtick
        elif char == "{" and (braces or previous == "$"):
            braces += 1
        elif char == "}" and braces:
            braces -= 1
        kept.append(char)
        previous = "$$" if char == previous == "$" else char
        index += 1
    return "".join(kept)


def tokenize(command: str) -> list[str]:
    """The command's words and shell operators, or a failure.

    `punctuation_chars` is what makes `&&` and `|` arrive as tokens of their
    own instead of being glued to the word beside them.

    `commenters` is emptied because shlex treats `#` as a comment character by
    default, even in the middle of a word, and drops everything after it -- but
    bash only starts a comment at a `#` that begins a word. So `git diff HEAD^#x
    /etc/passwd` reaches bash as three operands (`--no-index` is implied and it
    reads `/etc/passwd`), while a lexer with the default comment character sees
    only `git diff HEAD^` and lets the command through. The gate has to read the
    same words bash runs, so the comment character is turned off.

    A run of punctuation is split back into the pieces bash reads, so a
    `(` or `)` glued to a separator (`;(`, `);`, `&&(`) is the paren and the
    separator rather than a word of its own. See punctuation_pieces().

    An unquoted newline ends a command in bash the way `;` does, so it is
    lexed as punctuation rather than whitespace and comes out as a `\\n`
    token of its own, which OPERATORS splits on. shlex's default whitespace
    includes it, and left there `podman ps<newline>git diff --no-index a b`
    read as podman's arguments and the git command on the second line was
    never checked (#569). A quoted newline is inside a word in bash and
    stays inside the word here: shlex does not split in a quoted region.
    """
    lexer = shlex.shlex(command, posix=True, punctuation_chars="".join(sorted(PUNCTUATION)) + "\n")
    lexer.whitespace = " \t\r"
    lexer.whitespace_split = True
    lexer.commenters = ""
    tokens: list[str] = []
    for token in lexer:
        if len(token) > 1 and set(token) <= PUNCTUATION | {"\n"}:
            # A newline glued to other punctuation (`;\n`, `|\n`, `)\n\n`)
            # is a separator of its own, one token per newline.
            for run in re.split(r"(\n)", token):
                if len(run) > 1:
                    tokens.extend(punctuation_pieces(run))
                elif run:
                    tokens.append(run)
        else:
            tokens.append(token)
    return tokens


def punctuation_pieces(run: str) -> list[str]:
    """A glued run of shell punctuation as the tokens bash reads it as.

    Each paren is a token of its own, except that a `<` or `>` right before
    a `(` is the opening of a process substitution and stays with it, so
    `;<(` is `;` and `<(`. Whatever lies between parens is kept whole: it is
    the separator or redirection it was, and is_operator() and REDIRECTION
    read it as before.
    """
    pieces: list[str] = []
    for piece in re.split(r"([()])", run):
        if not piece:
            continue
        if piece == "(" and pieces and pieces[-1][-1] in "<>":
            piece = pieces[-1][-1] + piece
            pieces[-1] = pieces[-1][:-1]
            if not pieces[-1]:
                pieces.pop()
        pieces.append(piece)
    return pieces


# The stand-in raw_words() hides a quoted or escaped character behind from the
# lexer: a supplementary private-use code point, which no shell word needs and
# shlex reads as an ordinary word character. One code point serves for every
# hidden character, since the lexer keeps each stand-in, in order, so they are
# restored in the order they were hidden. A code point per character would cap
# a command at the 131,072 the two private-use planes hold.
HIDDEN = 0xF0000
STAND_IN = chr(HIDDEN)


def raw_words(command: str) -> list[str]:
    """The words of tokenize(command) as they were typed -- quote marks and
    backslashes kept -- in the same order, one per token.

    shlex hands back `/usr/bintimeout` for `/usr/bin\\timeout`, which is the
    word bash runs; Claude Code's matcher reads the text as typed and cuts
    it at the backslash, where it finds `timeout` and steps over it. A check
    of what the matcher steps over needs the typed text. Every quoted or
    escaped character, the quote marks and escaping backslashes included, is
    swapped for a private-use stand-in before the lexer runs, so it splits
    exactly where it splits the command -- only an unquoted blank or
    operator is left for it to split on -- and each word is then read back
    with its stand-ins restored. The quoting rules are shlex's own, the ones
    tokenize() lexes by, since lining up with its words is the point.
    """
    if STAND_IN in command:
        raise ValueError("the command holds the private-use character raw_words() uses")
    hidden: list[str] = []

    def hide(char: str) -> str:
        hidden.append(char)
        return STAND_IN

    encoded: list[str] = []
    quote = ""
    escaped = False
    index = 0
    while index < len(command):
        char = command[index]
        if escaped:
            escaped = False
            encoded.append(hide(char))
        elif quote:
            if char == quote:
                quote = ""
            elif quote == '"' and char == "\\" and command[index + 1 : index + 2] in ('"', "\\"):
                escaped = True
            encoded.append(hide(char))
        elif char == "\\":
            escaped = True
            encoded.append(hide(char))
        elif char in "'\"":
            quote = char
            encoded.append(hide(char))
        else:
            encoded.append(char)
        index += 1
    restored = iter(hidden)
    words = [
        "".join(next(restored) if char == STAND_IN else char for char in word)
        for word in tokenize("".join(encoded))
    ]
    if next(restored, None) is not None:
        # A stand-in the lexer dropped would shift every later one onto the
        # wrong word; refused rather than read misaligned.
        raise ValueError("the lexer dropped a character raw_words() hid")
    return words


def is_operator(token: str) -> bool:
    return token in OPERATORS or bool(token) and set(token) <= {"&", "|", ";"}


def segments(tokens: list[str], masked: list[str]) -> list[tuple[list[str], list[str]]]:
    """The token list split into commands on the shell operators bash honours.

    `masked` is the same list lexed from mask_quotes(); a token is a
    separator only when its masked twin is, so a quoted `;` or `|` stays a
    word of its command. A `$(...)` is a nested command: its words become a
    segment of their own, and the command around it goes on after the `)`
    with the `$` still in place, so `>$(printf cosign.pub) git diff HEAD`
    is one command whose redirection names a target built at runtime, and
    a split that ended the command at the `(` had put that redirection in a
    segment with no git in it (review on #414). A `<(...)` or `>(...)` is
    nested the same way, with its opening token kept in the outer command.

    Each segment is returned as (words, twins): the tokens of the command
    and their masked copies in the same order, so a check that needs to
    know what bash would quote -- expands_at_runtime() -- can read the twin
    of the word it is judging.
    """
    return [
        ([tokens[index] for index in positions], [masked[index] for index in positions])
        for positions in segment_positions(tokens, masked)
    ]


def segment_positions(tokens: list[str], masked: list[str]) -> list[list[int]]:
    """segments(), as the positions in `tokens` each command's words stand
    at, so a list lined up with the tokens -- raw_words() -- is split the
    same way."""
    found: list[list[int]] = [[]]
    outer: list[list[int]] = []
    for index, (_, twin) in enumerate(zip(tokens, masked, strict=True)):
        if twin == "(" and found[-1] and tokens[found[-1][-1]].endswith("$"):
            outer.append(found.pop())
            found.append([])
            continue
        if twin in PROCESS_SUBSTITUTION:
            # A process substitution is a nested command too, and the `<(`
            # stays in the outer command as the operand it becomes, so
            # `shellcheck <(printf x) >cosign.pub` is one shellcheck command
            # whose redirection is its own (review on #420), and the `<(`
            # refusal for a git word still sees its token.
            found[-1].append(index)
            outer.append(found.pop())
            found.append([])
            continue
        if twin == ")" and outer:
            found.append(outer.pop())
            continue
        if is_operator(twin):
            found.append([])
            continue
        found[-1].append(index)
    return [positions for positions in found if positions]


def bare(token: str) -> str:
    """A token with substitution punctuation stripped from its front, so the
    `git` in `$(git diff ...)` is read as the command it is."""
    for prefix in VERB_PREFIXES:
        while token.startswith(prefix):
            token = token[len(prefix) :]
    return token


# The directories a wrapper spelled as a path may name and still be read as
# the wrapper: where the distribution installs these programs, which the
# session cannot write. See spelled_wrapper_path().
WRAPPER_DIRECTORIES = ("/usr/bin/", "/bin/")


def wrapper_basename(token: str) -> str:
    """The last path component of a word, cut at `/` or `\\` -- the name
    Claude Code's matcher reads a wrapper word as (it strips the path with
    `replace(/^.*[\\\\/]/, "")`) before it steps over the word."""
    return re.split(r"[\\/]", bare(token))[-1]


def wrapper_word(token: str, raw: str) -> str | None:
    """The wrapper a word is read as, or None.

    Either reading makes it one: the last component of the word as typed
    (`raw`), which is what Claude Code's matcher cuts -- `/usr/bin\\timeout`
    is `timeout` to it -- or of the word as bash reads it (`token`), which is
    what runs -- `"nohup"` is nohup to bash."""
    for reading in (raw, token):
        name = wrapper_basename(reading)
        if name in COMMAND_WRAPPERS:
            return name
    return None


def plain_wrapper_spelling(raw: str, name: str) -> bool:
    """Is this word, as typed, the wrapper `name` itself: the bare name, or
    the name in one of WRAPPER_DIRECTORIES, with no quote or backslash?"""
    spelled = bare(raw)
    return spelled == name or spelled in {directory + name for directory in WRAPPER_DIRECTORIES}


def assignment(token: str) -> str | None:
    """The variable name in a `NAME=value` or `NAME+=value` prefix, or None.

    Both of bash's assignment operators are read, and the longer one first:
    `NAME+=value` is an assignment to bash as surely as `NAME=value` is, and
    splitting on `=` alone reads its name as `NAME+`, which is not an
    identifier -- so the word was not an assignment to step over, and the
    walk below took it for the name of the command.
    """
    word = bare(token)
    for operator in ASSIGNMENT_OPERATORS:
        name, found, _ = word.partition(operator)
        if found and name.isidentifier():
            return name
    return None


def after_redirection(segment: list[str], index: int) -> int:
    """The index just past the redirection whose operator is at `index`.

    A redirection is its operator and the token after it, the target. A
    target that opens a backtick substitution runs to the token that closes
    it, since shlex splits the substitution's words apart: `` >`printf
    cosign.pub` shellcheck contrib/aib `` still finds its name at shellcheck
    (review on #420, for the name walk before it).
    """
    index += 1  # the operator
    if index < len(segment):
        target = segment[index]
        index += 1  # the target
        if target.startswith("`") and not (len(target) > 1 and target.endswith("`")):
            while index < len(segment) and not segment[index - 1].endswith("`"):
                index += 1
    return index


class OverBudget(Exception):
    """Raised when reading a command outlasts REFUSAL_BUDGET_SECONDS, or
    goes past EVAL_DEPTH_LIMIT evals; the message is the refusal."""


def spend() -> None:
    """Raise OverBudget once the deadline budgeted_refusal() set has passed.

    Called in each loop whose count grows with the command, so a command
    crafted to keep the hook reading is refused before the hook times out.
    """
    if _deadline is not None and time.monotonic() > _deadline:
        raise OverBudget(
            f"the gate could not finish reading this command within "
            f"{REFUSAL_BUDGET_SECONDS:g} seconds, and Claude Code runs a command "
            "whose hook times out, so it is refused rather than left half-read; "
            "split it into shorter commands"
        )


class Invocation(NamedTuple):
    """A segment read as the command bash would run.

    `words` are the words the command receives, its own name first; `twins`
    are their masked copies and `raws` the words as typed (raw_words()), in
    the same order, for a check that has to know what bash would quote or
    what the text was. `wrappers` are the wrapper words stepped over before
    the name, each as bash reads it and as typed, and `wrapped` says whether
    there were any; `name` is the token that named the command as it was
    typed (before a path or a substitution prefix was stripped from it),
    `assignments` are the variables assigned before the name, which are the
    command's environment rather than its arguments, and `assigned` are
    those assignment words whole, each with its twin, plus an array element
    assignment read as the name, for assignment_substitution().
    """

    words: list[str]
    twins: list[str]
    raws: list[str]
    wrappers: list[tuple[str, str]]
    name: str
    assignments: list[str]
    assigned: list[tuple[str, str]]

    @property
    def wrapped(self) -> bool:
        """Was a wrapper stepped over before the name?"""
        return bool(self.wrappers)


def coproc_name(raws: list[str], index: int) -> bool:
    """Is the word at `index`, just after `coproc`, the NAME bash gives the
    coprocess rather than its command?

    bash reads a NAME there only in front of a compound command, so `coproc
    NAME { git diff HEAD; }` runs the group and `coproc git diff HEAD` runs
    git. A name is an identifier typed without quotes.
    """
    return (
        index + 1 < len(raws)
        and raws[index].isidentifier()
        and (raws[index + 1] in ("{", "(", "((", "[[") or raws[index + 1] in COMPOUND_OPENERS)
    )


def command_words(
    segment: list[str], twins: list[str] | None = None, raws: list[str] | None = None
) -> Invocation:
    """The words of a segment that the command receives, in order.

    A redirection -- its operator, its target and a descriptor written before
    it -- is the shell's, not the command's, and bash lets it stand anywhere
    in the simple command, so `>cosign.pub shellcheck x` and `shellcheck
    >cosign.pub x` both come back as `['shellcheck', 'x']`; reading the `>`
    as the name left the whole segment unchecked. A target that opens a
    backtick substitution runs to the token that closes it, since shlex
    splits the substitution's words apart: `` >`printf x` git diff `` still
    finds its name at git. A reserved word in front of the command (`if`,
    `then`, `do`, `!`, `coproc`) is the shell's as well: read as the name it hid the
    `cd` of `if cd /tmp; then git diff -- x .env; fi` and the `unset` of
    `then unset GIT_CONFIG_COUNT`. A leading assignment and a leading wrapper word
    (`time`, `command`, `env`, recognised by wrapper_word(), so
    `/usr/bin/env` too) are stepped over too, since neither is part of the
    prefix an allow rule matches; the assignment is kept, because a variable
    set on a gated command is the environment it runs under, and so is the
    wrapper word, because a path to it may name some other file
    (spelled_wrapper_path()).

    The first word left is the command's name, with a leading path stripped,
    so `/usr/bin/git` and `git` are one command. `wrapped` says whether a
    wrapper was stepped over: its own options come before the name it runs
    (`command -p shellcheck x`), so gated_prefix() and git_arguments() then
    look at every later word rather than only the first.

    This is the one walk. It used to be three -- one for git's name, one for
    the gated prefixes, one for shellcheck's operands -- which is how `env
    git diff --no-index a b` came to be read as a git invocation by none of
    them (#428).
    """
    if twins is None:
        twins = segment
    if raws is None:
        raws = segment
    words: list[str] = []
    kept: list[str] = []
    typed: list[str] = []
    assignments: list[str] = []
    assigned_words: list[tuple[str, str]] = []
    wrappers: list[tuple[str, str]] = []
    name = ""
    index = 0
    while index < len(segment):
        token = segment[index]
        if REDIRECTION.match(token):
            index = after_redirection(segment, index)
            continue
        if (
            DESCRIPTOR.match(token)
            and index + 1 < len(segment)
            and REDIRECTION.match(segment[index + 1])
        ):
            index += 1  # the descriptor; the operator is next
            continue
        if token.startswith(PROCESS_SUBSTITUTION):
            index += 1  # the substitution's opening; its body is a segment of its own
            continue
        if not words:
            # A reserved word bash reads in front of a command, typed with no
            # quote or backslash: `then cd /tmp` runs cd.
            if raws[index] in LEADING_RESERVED_WORDS:
                if raws[index] == "coproc" and coproc_name(raws, index + 1):
                    index += 1  # `coproc NAME while ...`: the name is not the command
                index += 1
                continue
            assigned = assignment(token)
            if assigned is not None:
                assignments.append(assigned)
                assigned_words.append((token, twins[index]))
                index += 1
                continue
            if wrapper_word(token, raws[index]) is not None:
                wrappers.append((token, raws[index]))
                index += 1
                continue
            if ARRAY_ELEMENT_ASSIGNMENT.match(token):
                assigned_words.append((token, twins[index]))
            name = token
            words.append(bare(token).rsplit("/", 1)[-1])
        else:
            words.append(token)
        kept.append(twins[index])
        typed.append(raws[index])
        index += 1
    return Invocation(words, kept, typed, wrappers, name, assignments, assigned_words)


def name_positions(invocation: Invocation) -> range:
    """Where in `words` the name of the command may stand.

    Behind a wrapper the name may follow the wrapper's own options (`command
    -p shellcheck x`, `env -i podman images`, `timeout 5 shellcheck x`), so
    every word is tried as the start; without one, only the first word names
    the command. Trying every word behind a wrapper can only over-refuse --
    an operand that happens to spell a gated name is read as the command --
    and modelling each wrapper's options is where the next hole hides.
    """
    if invocation.wrapped:
        return range(len(invocation.words))
    return range(min(len(invocation.words), 1))


def spelled_wrapper_path(invocation: Invocation) -> tuple[str, str, str] | None:
    """The first word read as a wrapper here that is not spelled as the
    wrapper, as typed, as read by bash, and the wrapper it passes for; or
    None.

    Claude Code's matcher cuts a wrapper word as typed at its last `/` or
    `\\` and steps over `./shim/nohup`, `'./shim\\nohup'` and
    `/usr/bin\\timeout` as `nohup` and `timeout`, matching the allow rule
    against the words after them. bash runs the file the word names -- one
    the session can have written itself, which can then read or write
    anything, or `/usr/bintimeout`, which does not exist, while the
    redirection on the command still truncates its target. Only the bare
    name and a path in WRAPPER_DIRECTORIES, typed with no quote or
    backslash, are the wrapper; a path bash builds at runtime (`$D/nohup`)
    is neither. The words read are the ones stepped over before the name
    and, behind a wrapper, every word, the same places name_positions()
    looks for a name.
    """
    behind = zip(invocation.words, invocation.raws) if invocation.wrapped else ()
    for token, raw in (*invocation.wrappers, *behind):
        name = wrapper_word(token, raw)
        if name is not None and not plain_wrapper_spelling(raw, name):
            return raw, token, name
    return None


def gated_prefix(invocation: Invocation) -> tuple[str, ...] | None:
    """The GATED_PREFIXES entry this invocation's leading words match, or None."""
    for start in name_positions(invocation):
        candidates = [
            bare(invocation.words[start]).rsplit("/", 1)[-1],
            *invocation.words[start + 1 :],
        ]
        for prefix in GATED_PREFIXES:
            if tuple(candidates[: len(prefix)]) == prefix:
                return prefix
    return None


def git_position(invocation: Invocation) -> int | None:
    """The position in `words` of the word naming `git`, or None when this
    is not a git invocation.

    The name is looked for exactly where gated_prefix() looks for one of
    its own, so `env git diff --no-index a b`, `nice git ...` and
    `/usr/bin/git ...` are the git invocation they run as.
    """
    for start in name_positions(invocation):
        if bare(invocation.words[start]).rsplit("/", 1)[-1] == "git":
            return start
    return None


def git_arguments(invocation: Invocation) -> list[str] | None:
    """The words a `git` invocation receives, or None when this is not one.

    A redirection and its target are not in `words`, which is why `git diff
    HEAD </dev/null` is not read as a `/dev/null` operand.
    """
    start = git_position(invocation)
    return None if start is None else invocation.words[start + 1 :]


def unlisted_git_subcommand(invocation: Invocation) -> bool:
    """Does this git invocation run a subcommand no allow row covers?

    True only when every word read as `git` here is followed by a plain
    subcommand that does not start with an ALLOWED_GIT_SUBCOMMANDS name.
    Anything less certain is read as allow-listed and keeps every check: a
    global option before the subcommand (`git -C x diff`, `git --no-pager
    log`), a subcommand bash builds or rewrites (`git $CMD`, `git 'diff'`,
    `git {commit,diff}`), and a wrapper whose operands spell `git` in front of
    the real command (`env -u git git diff`, where the first `git` is a
    variable name and the second runs `diff`).
    """
    positions = [
        start
        for start in name_positions(invocation)
        if bare(invocation.words[start]).rsplit("/", 1)[-1] == "git"
    ]
    if not positions:
        return False
    for start in positions:
        following = start + 1
        if following >= len(invocation.words):
            return False
        word = invocation.words[following]
        if invocation.raws[following] != word or not PLAIN_SUBCOMMAND.fullmatch(word):
            return False
        if word.startswith(ALLOWED_GIT_SUBCOMMANDS):
            return False
    return True


def git_expanding_glob(invocation: Invocation) -> str | None:
    """The first word of a git invocation that bash rewrites into file names
    before it runs -- one with an unquoted `*`, `?` or `[` -- or None.

    Read off the masked twin, so `git diff -- 'tests/*.py'` -- a pathspec
    git globs itself -- is left alone while `git diff HEAD --outp*` is not:
    with a file named `--output=cosign.pub` in the working directory, bash
    hands git that name and refused_long(), which reads the word as typed,
    never sees it (#479). The wrapper words in front of `git` are read too,
    because bash expands them first as well: beside a file named `-Sgit diff
    --output=cosign.pub HEAD --`, `env -S* git diff HEAD` hands env that
    name as its split string, and the git it runs carries `--output` (Codex
    on #480). A glob in a redirection target is
    unsafe_reading_redirection()'s, and one on another command of the same
    string is not this invocation's.
    """
    if git_position(invocation) is None:
        return None
    for word, twin in zip(invocation.words, invocation.twins, strict=True):
        if any(char in twin for char in GLOB):
            return word
    return None


def gated_name(words: list[str], start: int) -> str | None:
    """The gated command `words[start:]` runs, if it is one: `git`, or the
    GATED_PREFIXES entry its leading words match, spelled out. None
    otherwise."""
    bare_word = bare(words[start]).rsplit("/", 1)[-1]
    if bare_word == "git":
        return "git"
    # Only as many words as the longest prefix: copying the rest made reading
    # every position of a long command string cost the square of its words.
    candidates = [bare_word, *words[start + 1 : start + GATED_PREFIX_WORDS]]
    for prefix in GATED_PREFIXES:
        if tuple(candidates[: len(prefix)]) == prefix:
            return " ".join(prefix)
    return None


def command_start(invocation: Invocation) -> int | None:
    """The position in `words` where the gated command's own name was
    found, whether that is `git` or a GATED_PREFIXES entry, or None.

    gated_prefix() and git_arguments() each run this same search and stop
    at their own match; kept here as one search so a wrapper's own option
    words -- which stand at every position before this one when the
    invocation is wrapped -- can be told from the command's, for
    wrapper_chdir().
    """
    for start in name_positions(invocation):
        if gated_name(invocation.words, start) is not None:
            return start
    return None


def long_option_name(token: str) -> str | None:
    """The name half of a long-option word (`--chdir` of `--chdir=/tmp`),
    or None when this is not a long option at all -- `--` alone is
    excluded too, since it is the operand separator rather than an
    option with an empty name.
    """
    if not token.startswith("--") or token == "--":
        return None
    return token.split("=", 1)[0]


def long_option_abbreviates(name: str, full: str) -> bool:
    """Does `name` (a long option's own name, `--` included, no `=value`)
    reach `full` the way GNU getopt_long resolves an unambiguous prefix?
    The env callers have already picked a `full` no other option of the
    same program begins the same way, which is what makes the prefix
    unambiguous without walking that program's whole option table --
    refused_long() reads git's own abbreviated long options the same way.
    xargs_option_takes_next_word() walks xargs's whole table instead, and
    reads a prefix shared with an entry that takes a value as taking one.
    """
    return len(name) > 2 and full.startswith(name)


def xargs_option_takes_next_word(word: str) -> bool:
    """May xargs read the word after this option word as the option's value?

    Answered for the reading that finds the most commands, not only GNU's:
    a yes sends xargs_command_starts() down both readings, so a wrong yes
    can only over-refuse and a wrong no is a hole. See XARGS_FLAG_SHORT.
    """
    name = long_option_name(word)
    if name is not None:
        if "=" in word:
            return False
        return any(
            long_option_abbreviates(name, full) for full in XARGS_VALUED_LONG
        ) or not any(long_option_abbreviates(name, full) for full in XARGS_PLAIN_LONG)
    for index, letter in enumerate(word[1:], start=1):
        if letter in XARGS_FLAG_SHORT:
            continue
        if letter in XARGS_ATTACHED_SHORT:
            return False
        return index == len(word) - 1
    return False


def xargs_command_starts(words: list[str], index: int) -> list[int]:
    """Every position in `words` where the command run by the `xargs` at
    `index` may start.

    xargs stops reading options at its first word that is not one (GNU's
    getopt runs in `+` mode), and `--` ends them outright. An option that
    may take the next word as its value forks the walk -- that word read as
    the value, and read as the command -- so the answer is a list: `xargs
    -I {} git diff {}` has git at one reading and `{}` at the other.
    """
    starts: list[int] = []
    pending = [index + 1]
    seen: set[int] = set()
    while pending:
        position = pending.pop()
        if position >= len(words) or position in seen:
            continue
        seen.add(position)
        word = words[position]
        if word == "--":
            if position + 1 < len(words):
                starts.append(position + 1)
            continue
        if word.startswith("-") and word != "-":
            pending.append(position + 1)
            if xargs_option_takes_next_word(word):
                pending.append(position + 2)
            continue
        starts.append(position)
    return starts


def xargs_feeds(words: list[str], index: int) -> str | None:
    """The gated command the `xargs` at `words[index]` runs, or None.

    The command it runs may be another wrapper (`xargs nice git diff`,
    `xargs timeout 5 shellcheck`, `xargs flock /tmp/l git diff`), and then
    the gated name is looked for at every later word, the way
    name_positions() looks behind a wrapper; or another xargs, which is read
    the same way this one is.
    """
    for start in xargs_command_starts(words, index):
        name = bare(words[start]).rsplit("/", 1)[-1]
        if name == "xargs":
            fed = xargs_feeds(words, start)
        elif wrapper_basename(words[start]) in COMMAND_WRAPPERS | OPAQUE_WRAPPERS:
            fed = next(
                (
                    found
                    for later in range(start + 1, len(words))
                    if (found := gated_name(words, later)) is not None
                ),
                None,
            )
        else:
            fed = gated_name(words, start)
        if fed is not None:
            return fed
    return None


def xargs_fed_command(invocation: Invocation) -> str | None:
    """The gated command an `xargs` in this invocation runs, or None.

    xargs appends the words it reads from standard input, or from the file
    its `-a` names, to the command it runs, so `printf '%s\\n' /dev/null
    ./cosign.key | xargs git diff` hands git two operands that are not in
    this string, and Claude Code's matcher accepts `xargs git diff` for the
    `git diff:*` row. The xargs is looked for wherever command_words() looks
    for a name -- the first word, or behind a wrapper any word (`timeout 5
    xargs git diff`) -- and it may itself stand behind `nice` or `env`,
    which command_words() has already stepped over. An xargs whose command
    is not gated (`xargs echo`, `xargs grep -n git`) is None: no allow rule
    matches it, so Claude Code prompts.
    """
    for start in name_positions(invocation):
        if bare(invocation.words[start]).rsplit("/", 1)[-1] == "xargs":
            fed = xargs_feeds(invocation.words, start)
            if fed is not None:
                return fed
    return None


def string_gated_name(word: str) -> str | None:
    """The gated command a command string in this word names, or None.

    The string is the word itself when it holds more than one word of its
    own (`watch 'git diff ...'`, `flock /tmp/l -c 'git diff ...'`), or a
    value attached to an option in the same word: after the `=` of a long
    option (`flock --command='git diff ...'`, `env --split-string='...'`),
    or after any letter of a short-option cluster (`flock -c'git diff
    ...'`, `env -iS'git diff ...'`, `env -Sgit diff ...`, where env
    re-splits `git` and runs it with the words after). Which letter takes a
    value is not modelled, so every one is tried, which can only
    over-refuse. Its words are cut at COMMAND_STRING_SEPARATORS and read
    with gated_name() at every position, the way name_positions() reads
    the words behind a wrapper. A single word that is not an option is left
    to gated_name() on the invocation's own words.
    """
    for text in command_string_texts(word):
        pieces = [piece for piece in COMMAND_STRING_SEPARATORS.split(text) if piece]
        for start in range(len(pieces)):
            spend()
            found = gated_name(pieces, start)
            if found is not None:
                return found
    return None


def later_gated_command(invocation: Invocation) -> str | None:
    """The gated command a later word of the invocation starts, or names in a
    command string it carries, or None.

    git_position() and gated_prefix() read the command's own name behind the
    wrappers name_positions() steps over. A shell or eval hands the command
    over as a later word (`eval git diff -- x .env`) or inside a string
    (`sh -c 'git diff -- x .env'`), and it runs in whatever directory an
    earlier cd left, so the directory-change refusal reads every later word
    the way opaque_wrapper_command() does. A command after a cd that leaves
    the checkout and names git only as data (`cd /tmp && echo git diff`) is
    over-refused; that is the cheap side.
    """
    words = invocation.words
    for index in range(1, len(words)):
        spend()
        found = gated_name(words, index) or string_gated_name(words[index])
        if found is not None:
            return found
    return None


def redirected_substitutions(segment: list[str], twins: list[str]) -> list[str]:
    """The redirection words of a command in which bash runs a command
    substitution, as command strings of their own.

    `cat <<< "$(git diff --no-index a .env)"` and `echo >"$(...)"` reach the
    scan as one quoted word after the operator, which command_words() drops
    with the redirection, while bash runs what is inside it.
    """
    return [
        segment[index]
        for index in range(1, len(segment))
        if REDIRECTION.match(twins[index - 1])
        and carries_command_substitution(segment[index], twins[index])
    ]


def gated_command(invocation: Invocation, redirected: Iterable[str] = ()) -> str | None:
    """The gated command an invocation runs, under its own name, as a later
    word or in a command string it carries, or None.

    A quoted substitution in a value it assigns runs a command too, and is no
    word of the invocation: `cd /tmp; x="$(git diff -- a .env)"`, and the same
    in a list value, `x=("$(git diff -- a .env)")` (#1143). So does one in a
    redirection word, which the caller passes as `redirected`.
    """
    prefix = gated_prefix(invocation)
    if prefix is not None:
        return " ".join(prefix)
    if git_position(invocation) is not None:
        return "git"
    values = [assignment_substitution(word, twin) for word, twin in invocation.assigned]
    values.append(name_substitution(invocation))
    values.extend(redirected)
    return later_gated_command(invocation) or next(
        filter(None, map(fed_gated_name, filter(None, values))), None
    )


def opaque_wrapper_command(invocation: Invocation) -> tuple[str, str] | None:
    """The wrapper and the gated command it hides, or None.

    Two shapes, both refused whatever the gated command's own arguments are:

    - an OPAQUE_WRAPPERS program as the command (`flock /tmp/l git diff`,
      `chrt -o -- -0 git diff`) or behind a stepped-over wrapper (`nice
      find . -exec git diff ...`), with a gated command at any later word or
      in a command string at any later word (`watch 'git diff ...'`);
    - a command string in front of the gated command's own name behind a
      stepped-over wrapper (`env -S 'git diff ...'`, `timeout 5 sh -c 'git
      diff ...'`), whose words the checks after this one never see as
      words. Words after the gated name are that command's own arguments
      (`timeout 5 git log --grep 'git diff'`) and are not read here.
    """
    words = invocation.words
    if invocation.wrapped:
        start = command_start(invocation)
        reach = range(start if start is not None else len(words))
    else:
        reach = range(min(len(words), 1))
    for index in reach:
        # Position 0 is read from `invocation.name`, as wrapper_chdir() does:
        # command_words() cut the first word at its last `/`, which turns
        # `-S'git diff --no-index /dev/null .env'` into `null .env`.
        word = invocation.name if index == 0 else words[index]
        name = next(
            (
                found
                for reading in (word, invocation.raws[index])
                if (found := wrapper_basename(reading)) in OPAQUE_WRAPPERS
            ),
            None,
        )
        if name is not None:
            for later in range(index + 1, len(words)):
                spend()
                found = gated_name(words, later) or string_gated_name(words[later])
                if found is not None:
                    return name, found
        elif invocation.wrapped:
            found = string_gated_name(word)
            if found is not None:
                wrapper = wrapper_word(*invocation.wrappers[-1]) or "the wrapper"
                return wrapper, found
    return None


def command_string_texts(word: str) -> Iterator[str]:
    """The command strings a word may hand to a shell or re-split: the word
    itself when it holds more than one word of its own, the value after a
    long option's `=`, and every tail of a short-option cluster, the readings
    string_gated_name() tries.

    Yielded one at a time: a long cluster has as many tails as letters, each
    nearly as long as the word, so building them all up front cost the square
    of the word before spend() was reached.

    Each one is yielded again with its backslash-newline pairs joined
    (join_continuations()) when that changes it: the shell the string is
    handed to drops a `\\<newline>` outside single quotes before it reads a
    word, so `bash -c 'gi\\<newline>t diff ...'` runs git while neither
    `gi` nor `t` is a gated name. Single quotes around the string keep the
    pair from the top-level join. The extra reading can only add a
    refusal."""
    texts: list[str] = []
    if COMMAND_STRING_SEPARATORS.search(word):
        texts.append(word)
    if word.startswith("--") and "=" in word:
        texts.append(word.split("=", 1)[1])
    cluster = None if word.startswith("--") else re.match(r"-([A-Za-z0-9]+)", word)
    tails = (word[cut:] for cut in range(2, cluster.end() + 1)) if cluster else ()
    for text in itertools.chain(texts, tails):
        spend()
        if text:
            yield text
            joined = join_continuations(text)
            if joined != text:
                yield joined


def unquoted(text: str) -> str:
    """The text with every `$`, quote and backslash removed.

    The shell a command string is handed to drops quotes and backslashes
    before it looks a name up, so `g""it`, `gi\\t` and `$'git'` in a string
    all run git, while COMMAND_STRING_SEPARATORS cuts `g""it` into `g` and
    `it` and leaves `gi\\t` whole. Removing more than the shell would can
    only over-refuse.
    """
    return re.sub(r"[$\"'\\]", "", text)


def spells_a_gated_name(text: str) -> bool:
    """Does a word of this command string spell a gated name bash would
    expand or decode into (`/usr/bin/g?t`, `g{,}it`, `$'\\x67it'`)? See
    spelled_names(). The string is read with each extglob group written as
    `*` as well (extglob_flattened()), so `bash -c 'shopt -s extglob
    <newline> /usr/bin/g@(i)t diff ...'` is read. A string that cannot be
    split into words is not."""
    flattened = extglob_flattened(text)
    for reading in (text, *(flattened[:1] if flattened else ())):
        try:
            words = raw_words(reading)
        except ValueError:
            continue
        if any(spelled_names(word) for word in words):
            return True
    return False


def gated_command_strings(word: str) -> Iterator[str]:
    """The command strings a word carries that name a gated command, as
    written or once unquoted() has run, each in the readings
    unlisted_program_command() decides.

    A string that names one neither way is not read, so a string that
    passed before still passes unless the shell would find a gated name in
    it, or a word of it is one spelled_names() reads as a gated name
    (`/usr/bin/g?t`, `g{,}it`). tokenize() already joins `g""it` and
    `gi\\t` back into git, so the string as written is the reading for
    those. It keeps the `$` of bash's
    `$'...'` and `$"..."` quoting, though, so `$'git'` reaches gated_name()
    as `$git`, and when the caller's own words were tokenized the quotes are
    gone before the string gets here (`script -qc $'git diff ...'` hands
    over `$git diff ...`). So a string carrying a `$` is read a second time
    with every `$` dropped, which leaves its quoting as typed. That reading
    is never the only one, so it can only add a refusal."""
    for text in command_string_texts(word):
        if (
            string_gated_name(text) is None
            and string_gated_name(unquoted(text)) is None
            and not spells_a_gated_name(text)
        ):
            continue
        yield text
        if "$" in text:
            yield text.replace("$", "")


def unlisted_program_command(
    invocation: Invocation, cdpath: bool, changed: bool = False
) -> tuple[str, str, str] | None:
    """The program, the command it runs and why that command is refused, or
    None.

    COMMAND_WRAPPERS and OPAQUE_WRAPPERS name the wrappers this scan knows,
    but no list of programs that run their arguments as a command is
    complete: `setarch x86_64 git diff ...`, `prlimit git diff ...`,
    `setpriv git diff ...`, `strace -o log git diff ...` run git with the
    words after it, and `sh -c '...'` and `script -qc '...'` hand a shell
    the whole string. None of them matches an allow rule, so the default
    mode prompts, but bypass and auto modes prompt for nothing and #772
    settled that every gate refuses the protected action behind any wrapper.
    So when the command's own name is not a gated one, each later word where
    a gated command starts, and each command string a later word carries, is
    read as a command of its own with refusal(), and the invocation is
    refused when that command would be. A command it would leave alone stays
    alone (`uname git diff HEAD`, `rg 'git diff' docs`), and a string that is
    not valid shell is skipped, since a shell handed it runs nothing. A
    string is looked through for a gated name with its quoting removed too,
    since the shell joins `g""it` back into git (see gated_command_strings()). A
    program in ARGUMENT_ONLY_PROGRAMS, typed as its bare name or under
    WRAPPER_DIRECTORIES, is read only for the command substitutions bash
    runs in its words (`echo git diff --no-index a b` and
    `grep -rn 'git diff --no-index' docs` are not read, `echo "$(git diff
    --no-index a b)"` is), and so is a searcher in SEARCHER_PROGRAM_OPTIONS
    that carries none of the options naming a program (`rg -n 'git diff
    --no-index' docs`), and the value of one of gh's prose options
    (`gh pr create --title 'fix(gate): refuse git diff -O<file>'`).
    Wrapped invocations are not read here: name_positions() already reads
    every word behind a stepped-over wrapper as the possible name.
    `changed` is typed_refusal()'s flag from before this invocation, passed
    on to each nested reading as `cdpath` is (#972).
    """
    words = invocation.words
    if invocation.wrapped or not words or gated_name(words, 0) is not None:
        return None
    program = wrapper_basename(invocation.name)
    plain = plain_wrapper_spelling(invocation.raws[0], program)
    text_only = plain and (
        program in ARGUMENT_ONLY_PROGRAMS
        or (program in SEARCHER_PROGRAM_OPTIONS and not searcher_starts_a_program(program, words))
    )
    prose = gh_prose_positions(words) if plain and program == "gh" else set()
    gated_starts = 0
    for index in range(1, len(words)):
        spend()
        if (text_only or index in prose) and not carries_command_substitution(words[index], invocation.twins[index]):
            continue
        inner: list[str] = []
        if gated_name(words, index) is not None:
            gated_starts += 1
            if gated_starts > UNLISTED_PROGRAM_MAX_COMMANDS:
                return (
                    program,
                    words[index],
                    f"more than {UNLISTED_PROGRAM_MAX_COMMANDS} gated commands behind one "
                    "program are too many to read before the hook times out",
                )
            inner.append(" ".join(invocation.raws[index:]))
        elif wrapper_basename(words[index]) in COMMAND_WRAPPERS:
            # A wrapper behind the program is read from its own name, so its
            # options are read too: `prlimit --nofile=64 env -C /tmp git diff`
            # starts git in /tmp, which reading only from `git` on never sees.
            inner.append(" ".join(invocation.raws[index:]))
        for text in itertools.chain(inner, gated_command_strings(words[index])):
            try:
                tokenize(strip_comments(text))
            except ValueError:
                continue
            reason = refusal(text, cdpath=cdpath, changed=changed)
            if reason is not None:
                return program, text, reason
    return None


def env_short_option(token: str, letter: str) -> str | None:
    """Does this short-option word carry `letter` ("C" or "S"), and if so
    what value is attached to it in the same word (empty when the value
    is a separate word instead)? None when the word does not carry it --
    it is not a short-option word at all, or a different value-taking
    letter (ENV_VALUED_SHORT) claims the rest of the word first, the way
    refused_short() already stops its own walk at git's first value-taking
    letter.
    """
    if not token.startswith("-") or token.startswith("--"):
        return None
    for index, char in enumerate(token[1:], start=1):
        if char == letter:
            return token[index + 1 :]
        if char in ENV_VALUED_SHORT:
            return None
    return None


def wrapper_relocates(token: str) -> bool:
    """Is this wrapper option word GNU env's `-C`/`--chdir`, in any spelling
    env itself accepts?

    `token.split("=", 1)[0] in {"-C", "--chdir"}` -- an early exact-match
    test -- missed three spellings getopt gives env for free: the short
    option's argument attached with no separator at all (`-C/tmp/other`,
    not only `-C /tmp/other` or `-C=/tmp/other`, which env does not accept
    either but this scan need not reject), `-C` clustered behind one of
    env's own boolean options (`-iC/tmp/other` is `-i` then `-C/tmp/other`,
    and GNU env's own getopt_long clusters short options the way git's
    does), and any unambiguous abbreviation of the long option
    (`--chd=/tmp/other`, `--chdir` alone with the value a separate word).
    """
    name = long_option_name(token)
    if name is not None:
        return long_option_abbreviates(name, WRAPPER_RELOCATION_LONG)
    return env_short_option(token, "C") is not None



def wrapper_chdir(invocation: Invocation) -> str | None:
    """The wrapper option that relocates this invocation before its gated
    command runs, or None.

    Only the words ahead of command_start() are the wrapper's own --
    `env -C /tmp/other git diff` and `env --chdir=/tmp/other git diff`
    both put `git` at a later position than 0, and everything before it
    is env's, not git's. `-C` after the name is git's own diff option
    (`git diff -C`) and is left to global_refusal(), which only reads
    `-C` ahead of a subcommand -- there is none to be ahead of here, since
    this only runs when a wrapper was stepped over.

    Position 0 is read from `invocation.name` rather than
    `invocation.words[0]`: command_words() runs the first word through
    `bare().rsplit("/", 1)[-1]` to turn a path into a bare command name,
    and `--chdir=/tmp/other` has a `/` of its own -- the same walk would
    turn it into `other` and lose the option entirely. Every later
    position is stored unprocessed already.
    """
    if not invocation.wrapped:
        return None
    start = command_start(invocation)
    if start is None:
        return None
    for index in range(start):
        token = invocation.name if index == 0 else invocation.words[index]
        if wrapper_relocates(token):
            return token
    return None


# The words that name the project root to a `cd` without spelling its path.
PROJECT_DIRECTORY_WORDS = frozenset({"$CLAUDE_PROJECT_DIR", "${CLAUDE_PROJECT_DIR}"})


def checkout_root() -> str:
    """The real path of the checkout this hook guards: Claude Code's project
    directory, or the directory the hook was started in."""
    return os.path.realpath(os.environ.get("CLAUDE_PROJECT_DIR") or os.getcwd())


# The git subcommands settings.json allows that make, rename and remove no
# directory entry, for tree_reader().
TREE_READING_GIT_SUBCOMMANDS = frozenset({"status", "diff", "log", "show"})


def tree_reader(invocation: Invocation) -> bool:
    """Is this a git read that makes no directory a later cd could follow?

    Only the subcommand as git's first word counts: a global option ahead of
    it (`git -c x=y log`) or any other subcommand (`git checkout`, which
    writes a committed symlink into the tree) is read as one that may.
    `--output` is refused on its own, and a redirection makes a plain file,
    which a cd cannot enter.
    """
    arguments = git_arguments(invocation)
    return bool(arguments) and arguments[0] in TREE_READING_GIT_SUBCOMMANDS


def directory_change_leaves(
    invocation: Invocation, cdpath: bool, reached: set[str], changed: bool = False
) -> str | None:
    """The directory change this invocation makes, as typed, when it may move
    the shell out of the checkout; None when it is no directory change or
    one that stays inside.

    It is the shell's spelling of `git -C DIR` and `env -C DIR`, and every
    operand check here resolves paths against the checkout, so `cd /some/dir
    && git diff -- a.env b` passed as two in-tree operands while git ran
    outside any repository and printed both files (#911). A change stays
    inside only when its one operand is the project root (a literal path to
    it, or `$CLAUDE_PROJECT_DIR`) or a literal relative path with no `..`
    component whose real path is inside the checkout, symlinks resolved.

    A relative operand is resolved against every directory in `reached`, the
    set of directories the shell may already be in, and not against the
    checkout alone: bash resolves the second `cd` of `cd sub && cd data`
    against the first, so with `sub/data` a committed symlink out of the
    tree the pair left while each hop, read from the root, stayed inside
    (#916). It is a set rather than one current directory because a
    subshell's `cd` does not carry over: `(cd sub && x); (cd sub && x)`
    must not be read as `sub/sub` alone. A change that stays inside from
    every one of them adds what it reaches to `reached`.
    Anything this cannot read as a literal path leaves: no operand (HOME),
    `-` (OLDPWD), an option, a `~`, a `$`, a backtick or a glob, and every
    `popd`, which returns to a directory this string does not name. With
    CDPATH set, bash searches it for a relative name that does not start
    with `./`, so `cdpath` makes those leave too.

    `changed` is set once an earlier command of the same string has run
    that is not itself a directory change or a tree_reader() git read. The
    real path is read from the disk as it is before the string runs, so
    `ln -s .. t && cd t` resolved `t` as a missing name inside the checkout
    while bash followed the link the string had just made, out of it. Any earlier command may make,
    rename or replace a directory (`ln -s`, `mv`, `cp -s`, a checkout), so
    after one a relative operand leaves too; the project root, spelled
    literally or as `$CLAUDE_PROJECT_DIR`, still stays (#945).
    """
    words, twins = invocation.words, invocation.twins
    if words[:1] == ["builtin"]:
        words, twins = words[1:], twins[1:]
    if not words or words[0] not in DIRECTORY_CHANGERS:
        return None
    shown = " ".join(words)
    if words[0] == "popd" or len(words) != 2:
        return shown
    target, twin = words[1], twins[1]
    if target in PROJECT_DIRECTORY_WORDS and "$" in twin:
        return None
    if (
        not target
        or target.startswith(("-", "+"))
        or twin.startswith("~")
        or any(char in EXPANSION or char in GLOB for char in twin)
    ):
        return shown
    root = checkout_root()
    if target.startswith("/"):
        return None if os.path.realpath(target) == root else shown
    if changed or ".." in target.split("/") or (cdpath and not target.startswith("./")):
        return shown
    resolved = {os.path.realpath(os.path.join(start, target)) for start in reached}
    if not all(path == root or path.startswith(root + os.sep) for path in resolved):
        return shown
    reached |= resolved
    return None


def env_split_string_value(token: str) -> str | None:
    """The value attached to this word if it is any spelling of env's own
    `-S`/`--split-string` carrying it in the same word -- clustered or
    bare short (`-iS'...'`, `-S'...'`), the exact long option, or an
    unambiguous abbreviation of it (`--split-string='...'`, `--split='...'`)
    -- or None when the word carries no attached value this way: it may
    still be the option alone with its value the next word instead (see
    env_split_string_detached()), or an ordinary word altogether.
    """
    name = long_option_name(token)
    if name is not None:
        if long_option_abbreviates(name, WRAPPER_SPLIT_STRING_LONG) and "=" in token:
            return token.split("=", 1)[1]
        return None
    value = env_short_option(token, "S")
    return value if value else None


def env_split_string_detached(token: str) -> bool:
    """Is this word env's own `-S`/`--split-string`, in any spelling, with
    nothing attached to it -- so the next word is the string it re-splits?
    """
    name = long_option_name(token)
    if name is not None:
        return "=" not in token and long_option_abbreviates(name, WRAPPER_SPLIT_STRING_LONG)
    return env_short_option(token, "S") == ""


def assigned_environment(token: str, split: bool = False) -> tuple[str, str] | None:
    """The REFUSED_ENVIRONMENT row this word assigns, or None.

    Every spelling that puts a variable in a command's environment writes the
    assignment as a word: on the gated command itself (`SHELLCHECK_OPTS=x
    shellcheck ...`), as an argument to a wrapper (`env GIT_DIR=x git ...`,
    with or without `-i`), or in an earlier command of the same string
    (`export GIT_EXTERNAL_DIFF=x; git diff`, and `declare -x` or `typeset -x`
    where the tokenizer sees them). So the test is the word, and every word of
    the command is tested -- the assignment stands before the command name, so
    there is no invocation to scope it to at the point it is read.

    Bash has two assignment operators and both are matched: `+=` appends, and
    appending to an unset variable creates it, so the append spelling reaches
    the environment as surely as `=` does.

    `env -S`, in every spelling env itself accepts -- clustered or bare
    short, the exact long option, or an unambiguous abbreviation of it --
    re-splits its argument into a command line of its own, which puts the
    assignment and the command it runs inside a single word; the word is
    split on whitespace and each piece tested, and the option's own
    spelling is stripped from the front first (env_split_string_value()).
    env removes quotes inside that string as it splits it, so they are
    removed here too: `env -S "'BASH_ENV=x' cmd"` assigns BASH_ENV. `split`
    says the word is such a string, handed over as a word of its own.

    The token is the word with its quotes removed, so `SHELLCHECK_OPTS='-s
    bash'` and `env 'GIT_DIR'=/tmp/other` are found as readily as the bare
    form -- the second is not an assignment to bash at all, but `env` reads
    the argv string it becomes as one. A word that only quotes the assignment
    without making it (`grep 'SHELLCHECK_OPTS=' docs/SECURITY-AI.md`) is
    refused with the rest; a variable can be searched for by name alone.

    `readonly NAME=x` and a bare `declare NAME=x` do not export, so they reach
    no child; they are refused with the rest all the same, because the rule is
    the word that assigns the name rather than a model of which builtin
    exports. That direction over-refuses, which is the safe one.
    """
    word = bare(token)
    split_value = env_split_string_value(word)
    if split_value is not None:
        word = split_value
    if split or split_value is not None:
        word = word.replace("'", "").replace('"', "")
    for piece in word.split():
        name = assigned_name(piece)
        if name is None:
            continue
        for pattern, reach in REFUSED_ENVIRONMENT:
            if fnmatch.fnmatchcase(name, pattern):
                return name, reach
    return None


def assigned_name(piece: str) -> str | None:
    """The variable name a `NAME=`/`NAME+=` word assigns, or None.

    Looser than assignment(): `env 'NAME'=value` is not an assignment to bash
    at all, and the quotes are gone by the time this reads the word, so the
    name is taken from the text before the operator without asking whether
    bash would have honoured it. `env` reads the argv string it becomes as an
    assignment, which is the point.

    An array element assignment names its array: `PATH[0]=x` makes PATH an
    array whose first element bash searches for programs.

    Nor is the name held to the characters a variable name may have: bash
    exports a function `echo` as a variable named `BASH_FUNC_echo%%`, and
    `env 'BASH_FUNC_echo%%=() { x; }'` hands one to a script (#1077).
    """
    if ARRAY_ELEMENT_ASSIGNMENT.match(piece):
        return piece.partition("[")[0]
    for operator in ASSIGNMENT_OPERATORS:
        name, found, _ = piece.partition(operator)
        if found and name:
            return name
    return None


def names_settings_environment(word: str) -> bool:
    """Is this word (a `NAME` or a `NAME=value`) one of the settings env's
    variables, in the case bash and env read it in?"""
    return fnmatch.fnmatchcase(bare(word).split("=", 1)[0], SETTINGS_ENVIRONMENT)


def env_empties_or_unsets(words: list[str]) -> str | None:
    """The env option among `words` -- env's own arguments, from the first
    word after its name -- that empties the child's environment or removes a
    SETTINGS_ENVIRONMENT variable from it, or None.

    Every spelling env accepts is read: `-i`, a bare `-`, and
    `--ignore-environment` or an unambiguous abbreviation of it; `-u NAME`,
    `-uNAME`, `-iuNAME` clustered, and `--unset=NAME` / `--unset NAME` or
    an abbreviation. `-C` and `-S` take a value the same way `-u` does, so
    a cluster's scan stops there; `-a NAME` / `--argv0 NAME` is stepped over; the `-S` value is read as more of env's
    own words (env_split_empties_or_unsets()). The walk ends at the first word that is
    not one of env's options -- an assignment or the command it runs. `--`
    is read as an option word too: `env -- -i` runs a program named `-i`,
    which nothing does, so refusing it costs nothing.
    """
    index = 0
    while index < len(words):
        word = bare(words[index])
        if word == "-":
            return word
        if not word.startswith("-"):
            return None
        name = long_option_name(word)
        if name is not None:
            if long_option_abbreviates(name, WRAPPER_IGNORE_ENVIRONMENT_LONG):
                return word
            if long_option_abbreviates(name, WRAPPER_UNSET_LONG):
                if "=" in word:
                    value = word.split("=", 1)[1]
                else:
                    index += 1
                    value = words[index] if index < len(words) else ""
                if names_settings_environment(value):
                    return word
            elif long_option_abbreviates(name, WRAPPER_SPLIT_STRING_LONG):
                if "=" in word:
                    value = word.split("=", 1)[1]
                else:
                    index += 1
                    value = bare(words[index]) if index < len(words) else ""
                return env_split_empties_or_unsets(word, value, words[index + 1 :])
            elif "=" not in word and long_option_abbreviates(name, WRAPPER_RELOCATION_LONG):
                index += 1
            elif "=" not in word and long_option_abbreviates(name, WRAPPER_ARGV0_LONG):
                index += argv0_value_words(words, index)
            index += 1
            continue
        for position, char in enumerate(word[1:], start=1):
            if char == "i":
                return word
            if char in ENV_VALUED_SHORT:
                value = word[position + 1 :]
                if not value:
                    index += 1
                    value = bare(words[index]) if index < len(words) else ""
                if char == "u" and names_settings_environment(value):
                    return word
                if char == "S":
                    return env_split_empties_or_unsets(word, value, words[index + 1 :])
                break
            if char == "a" and position == len(word) - 1:
                index += argv0_value_words(words, index)
        index += 1
    return None


def argv0_value_words(words: list[str], index: int) -> int:
    """How many words after `words[index]` -- an env `-a` ending its
    cluster, or a `--argv0` with no `=` -- are its NAME and not env's
    command: one, unless that next word looks like an option, which is then
    read as one. Reading it as an option can only find more to refuse, so
    `env -a -i git log -p` stays refused, as it was before -a was read.
    """
    following = bare(words[index + 1]) if index + 1 < len(words) else "-"
    return 0 if following.startswith("-") else 1


def env_split_empties_or_unsets(option: str, value: str, rest: list[str]) -> str | None:
    """env_empties_or_unsets() for the words after an `-S`/`--split-string`.

    env splits the value into words and reads them as more of its own
    arguments, ahead of the words that follow it, so `env -S -i git log -p`
    is `env -i git log -p` and `env -S-u GIT_CONFIG_COUNT git log -p` is
    `env -u GIT_CONFIG_COUNT git log -p`. Reading the value as words in
    that position finds the same options the plain spellings are refused
    for. A value holding the command itself (`env -S 'git log -p'`) is
    refused on its own by the wrapper rule; this only adds what the split
    puts in front of env's later words.
    """
    if env_empties_or_unsets(value.split() + rest) is None:
        return None
    return option if option.endswith(value) else f"{option} {value}"


def wrapper_chain(invocation: Invocation) -> list[str]:
    """The wrapper words of an invocation and the option words that follow
    them, up to the command they run.

    command_words() steps over the leading wrappers, so `env -i git log`
    has `env` in `wrappers` and its `-i` as the first of `words`; a wrapper
    behind another wrapper's value (`timeout 5 env -i git log`) stays among
    `words`. The words are cut where the gated command's name stands, or,
    when none does, at the first word that is neither an option, a wrapper
    name nor a bare duration -- so `git grep env -i` and `nice grep env -i`
    keep their own `env` and `-i` as the operands they are.
    """
    if not invocation.wrapped:
        return []
    words = invocation.words
    limit = command_start(invocation)
    if limit is None:
        limit = 0
        while limit < len(words) and (
            bare(words[limit]).startswith("-")
            or wrapper_basename(words[limit]) in COMMAND_WRAPPERS
            or re.fullmatch(r"[0-9.]+[smhd]?", bare(words[limit]))
        ):
            limit += 1
    return [token for token, _ in invocation.wrappers] + words[:limit]


def removed_settings_environment(invocation: Invocation) -> str | None:
    """The words in this segment that take a SETTINGS_ENVIRONMENT variable
    out of a command's environment, or None.

    Five spellings do it, all of them plain builtin names or the plain
    `env` wrapper: `unset GIT_CONFIG_COUNT`, `export -n GIT_CONFIG_COUNT`,
    `declare +x` / `typeset +x GIT_CONFIG_COUNT`, `env -u GIT_CONFIG_COUNT`
    (or `--unset=`), and the two that empty the whole environment, `env -i`
    (or `-`, `--ignore-environment`) and bash's `exec -c`. Each was shown
    to run a planted bare repository's textconv program from `git log -p`
    with the settings env set (git 2.47.3, Danathar/sensi#705).

    Refused wherever it stands, like an assignment (assigned_environment()):
    an `unset` in an earlier command of the string reaches the later git,
    and the Bash tool's shell outlives one call, so one in a string that
    runs nothing gated reaches the next call's. The empty-environment
    spellings are refused whatever they run, since `env -i bash -c '...'`
    hands the emptied environment to a command this scan reads separately.
    Every wrapper position is read (wrapper_chain()), so `timeout 5 env -i
    git log -p` is read as surely as `env -i git log -p`.
    """
    words = invocation.words
    if words and words[0] == "unset":
        for word in words[1:]:
            if names_settings_environment(word):
                return f"unset {word}"
    if words and words[0] == "export":
        options = [bare(word) for word in words[1:] if bare(word).startswith("-")]
        if any(option != "--" and "n" in option[1:] for option in options):
            for word in words[1:]:
                if names_settings_environment(word):
                    return f"export -n {bare(word)}"
    if words and words[0] in UNEXPORT_FAMILY:
        options = [bare(word) for word in words[1:] if bare(word).startswith("+")]
        if any("x" in option[1:] for option in options):
            for word in words[1:]:
                if names_settings_environment(word):
                    return f"{words[0]} +x {bare(word)}"
    chain = wrapper_chain(invocation)
    for index, token in enumerate(chain):
        program = wrapper_basename(token)
        if program == "env":
            found = env_empties_or_unsets(chain[index + 1 :])
            if found is not None:
                return f"env {found}"
        elif program == "exec":
            # The chain is cut at the first word that is not an option, which
            # for `exec -a name -c bash -c '...'` is the name, so exec is read
            # from the whole invocation: the chain is a prefix of it.
            whole = [token for token, _ in invocation.wrappers] + invocation.words
            found = exec_empties_environment(whole[index + 1 :])
            if found is not None:
                return f"exec {found}"
    return None


def exec_empties_environment(words: list[str]) -> str | None:
    """The option word among `exec`'s options that carries -c, or None.

    bash reads exec's options with getopt (`cla:`), so -a NAME does not end
    them: `exec -a name -c git log -p` still empties the environment (#887).
    -a takes the rest of its word as the name when there is any (`-aname`,
    `-laname`), and the next word otherwise (`-a name`, `-la name`), and the
    scan goes on after either, up to the first word that is not an option.
    A word carrying a `c` anywhere is refused, even one where the c is part
    of an attached name (`-acat`): that is stricter than bash, never weaker.
    `--` holds no c and no a, so the scan reading on past it can only add a
    refusal.
    """
    position = 0
    while position < len(words):
        option = bare(words[position])
        if not option.startswith("-"):
            return None
        if "c" in option[1:]:
            return option
        name_at = option.find("a", 1)
        if name_at == len(option) - 1:
            position += 1  # -a NAME: the next word is the name, not an option
        position += 1
    return None


def builtin_assigned_environment(words: list[str]) -> tuple[str, str, str] | None:
    """The REFUSED_ENVIRONMENT name a builtin in this segment assigns as an
    operand, as (builtin, name, reach), or None.

    assigned_environment() reads the NAME=value word, and these builtins
    write no such word: `read -r HOME <<< planted`, `mapfile -t PATH < f`,
    `printf -v HOME %s planted`, `for HOME in planted; do git diff; done`
    and `getopts x HOME` each set the variable all the same, and HOME, PATH
    and the settings env are already exported, so the next git reads the
    new value.

    `read`, `mapfile` and `readarray` have every operand read, and every
    tail of an option word too, so `read -aHOME` and `read -raHOME` are
    found without a table of which option takes a value; an option value
    that happens to be a refused name (`read -p PATH line`) is refused as
    well, which only over-refuses. `printf` is read for `-v NAME` and
    `-vNAME`, the one place bash reads -v; a loop for its name; `getopts`
    for its second operand; `wait` for the value of its -p option, alone
    or clustered after -f and -n (`wait -np PATH`), up to its first
    operand. A subscript (`PATH[0]`) assigns the variable itself and is
    read without it.
    """
    words = [bare(word) for word in words]
    if not words:
        return None
    program, rest = words[0], words[1:]
    candidates: list[str] = []
    if program in OPERAND_ASSIGNERS:
        for word in rest:
            if word.startswith("-") and word != "--":
                candidates.extend(word[start:] for start in range(1, len(word)))
            else:
                candidates.append(word)
    elif program == "printf" and rest and rest[0].startswith("-v"):
        candidates.append(rest[0][2:] or (rest[1] if len(rest) > 1 else ""))
    elif program in LOOP_ASSIGNERS and rest:
        candidates.append(rest[0])
    elif program == "getopts":
        # bash reads getopts' own options with getopt, so a leading `--` ends
        # them and OPTSTRING and NAME follow it: `getopts -- ab PATH`.
        operands = rest[1:] if rest and rest[0] == "--" else rest
        if len(operands) > 1:
            candidates.append(operands[1])
    elif program == "wait":
        # bash reads wait's options with getopt, which stops at the first
        # operand and takes -p's value attached or as the next word. A value
        # taken from the next word is not that operand: a later -p is still
        # read, and bash assigns the last one.
        options = iter(rest)
        for word in options:
            if not word.startswith("-") or word == "--":
                break
            _, found, value = word.partition("p")
            if found:
                candidates.append(value or next(options, ""))
    for candidate in candidates:
        name = candidate.split("[", 1)[0]
        for pattern, reach in REFUSED_ENVIRONMENT:
            if fnmatch.fnmatchcase(name, pattern):
                return program, name, reach
    return None


def exported_function(words: list[str]) -> str | None:
    """The builtin in this segment that exports a function (`export -f`,
    `declare -fx`, `typeset -fx`), or None.

    The letters may be split over several option words, with `+` options
    among them (`declare +i -fx`), and `local -fx` does it inside a function.
    `export -fn` takes the export away and is left alone.
    """
    words = [bare(word) for word in words]
    if not words or words[0] not in DECLARING_BUILTINS:
        return None
    letters: set[str] = set()
    for word in words[1:]:
        if word.startswith("+"):
            continue
        if word == "--" or not word.startswith("-"):
            break
        letters.update(word[1:])
    if words[0] == "export":
        exports = "f" in letters and "n" not in letters
    else:
        exports = {"f", "x"} <= letters
    return words[0] if exports else None


def brace_declared_word(invocation: Invocation) -> tuple[str, str] | None:
    """(builtin, word) when an export-family builtin is given a brace list bash
    expands, or None.

    `export {BASH_ENV,X}=/tmp/x` sets both names and `export {-f,echo}` exports
    a function, and neither word reads as either. The twin is searched, so a
    quoted brace is left alone, and a `${NAME}` is taken out first.
    """
    words = builtin_words(invocation)
    if not words or bare(words[0]) not in DECLARING_BUILTINS:
        return None
    twins = invocation.twins[len(invocation.words) - len(words) :]
    for word, twin in zip(words[1:], twins[1:]):
        if EXPANDING_BRACE.search(PARAMETER_BRACES.sub("$", twin)):
            return bare(words[0]), word
    return None


def shell_options(words: list[str]) -> tuple[bool, str | None]:
    """(allexport turned on, the `-c` string) of the words after `set` or a
    shell's name."""
    allexport = command = False
    index = 0
    while index < len(words):
        word = words[index]
        index += 1
        if word in ("-", "--"):
            break
        if word.startswith("--"):
            continue
        if not word.startswith(("-", "+")):
            index -= 1
            break
        on = word.startswith("-")
        allexport = allexport or (on and "a" in word[1:])
        command = command or (on and "c" in word[1:])
        if "o" in word[1:]:
            allexport = allexport or (on and words[index : index + 1] == ["allexport"])
            index += 1
    return allexport, words[index] if command and index < len(words) else None


def allexport_and_function(text: str, depth: int = 0) -> tuple[bool, bool]:
    """(turns allexport on, defines a function) for a command text, the texts
    its `eval`, `trap` and `shell -c` run included.

    With allexport on, bash exports every function it defines. The two are not
    ordered against each other, which can only over-refuse.
    """
    scope = text_scope(text)
    if scope is None or depth > EVAL_DEPTH_LIMIT:
        return False, False
    tokens, masked, raws = scope
    allexport = False
    defines = any(
        masked[index] == "("
        and masked[index + 1] == ")"
        and not tokens[index - 1].endswith(("=", "$", "<", ">"))
        for index in range(1, len(tokens) - 1)
    ) or any(
        raw == "function"
        and (index == 0 or is_operator(masked[index - 1]) or raws[index - 1] in LEADING_RESERVED_WORDS)
        for index, raw in enumerate(raws)
    )
    for positions in segment_positions(tokens, masked):
        spend()
        invocation = command_words(
            [tokens[i] for i in positions],
            [masked[i] for i in positions],
            [raws[i] for i in positions],
        )
        words = [bare(word) for word in builtin_words(invocation)]
        if not words:
            continue
        program = words[0].rsplit("/", 1)[-1]
        inner = None
        if program == "set":
            allexport = allexport or shell_options(words[1:])[0]
        elif program == "shopt":
            letters = "".join(word[1:] for word in words[1:] if word.startswith("-"))
            allexport = allexport or ({"s", "o"} <= set(letters) and "allexport" in words)
        elif program in ("bash", "sh"):
            on, inner = shell_options(words[1:])
            allexport = allexport or on
        elif program == "eval":
            inner = " ".join(words[2:] if words[1:2] == ["--"] else words[1:])
        else:
            inner = trap_text(words)
        if inner is not None:
            inner_allexport, inner_defines = allexport_and_function(inner, depth + 1)
            allexport = allexport or inner_allexport
            defines = defines or inner_defines
    return allexport, defines


def evaluated_commands(
    words: list[str], depth: int = 0
) -> Iterator[tuple[str, list[str], list[str], list[Invocation]]]:
    """Each text an `eval` runs, as (text, tokens, masked, invocations),
    when `words` is an eval; the text of an eval inside it too.

    `eval` runs its text in this shell, so what the text assigns or unsets
    stays that way for the commands after it. bash joins eval's operands
    with spaces and reads the result as a command line, comments and
    backslash-newlines included, so the text is read here the way
    typed_refusal() reads a command. Text that does not split into words is
    not valid shell, runs nothing and is left alone. Text whose masked copy
    splits into a different number of words is yielded with no invocations,
    for typed_refusal() to refuse. Past EVAL_DEPTH_LIMIT the command is
    refused.
    """
    # Only the name is read bare: stripping an operand would take the parens
    # off `eval '(( PATH = 1 ))'` and leave no arithmetic to read.
    if not words or bare(words[0]) != "eval":
        return
    if depth >= EVAL_DEPTH_LIMIT:
        raise OverBudget(
            f"the command runs eval inside eval more than {EVAL_DEPTH_LIMIT} deep, "
            "further than this scan reads, so it is refused rather than left "
            "half-read; write the command it runs directly"
        )
    rest = words[2:] if words[1:2] == ["--"] else words[1:]
    try:
        text = join_continuations(strip_comments(" ".join(rest)))
        tokens = tokenize(text)
        masked = tokenize(mask_quotes_stripped(text))
        positioned = segment_positions(tokens, masked) if len(tokens) == len(masked) else []
        invocations = [
            command_words(
                [tokens[index] for index in positions], [masked[index] for index in positions]
            )
            for positions in positioned
        ]
    except ValueError:
        return
    yield text, tokens, masked, invocations
    for invocation in invocations:
        spend()
        yield from evaluated_commands(builtin_words(invocation), depth + 1)


def trapped_commands(
    words: list[str], depth: int = 0
) -> Iterator[tuple[str, list[str], list[str], list[Invocation]]]:
    """Each text a `trap` action runs, as evaluated_commands() yields one,
    when `words` is a trap; the evals and traps inside it too.

    The action runs in this shell, read as eval reads its text.
    """
    action = trap_text(words)
    if action is None:
        return
    for text, tokens, masked, invocations in evaluated_commands(["eval", "--", action], depth):
        yield text, tokens, masked, invocations
        for invocation in invocations:
            spend()
            yield from trapped_commands(builtin_words(invocation), depth + 1)


def later_text_refusal(text: str, tokens: list[str], masked: list[str]) -> str | None:
    """Why the text an eval or a trap action runs is blocked for what its
    expansions assign, or None.

    shlex keeps the backslash of a `\\$` inside double quotes, where bash
    drops it before the text is run, so the `$` is read as live.
    """
    text = text.replace("\\$", "$")
    arithmetic = arithmetic_named_environment(tokens, masked) or expansion_named_environment(text)
    if arithmetic is not None:
        return arithmetic_refusal(*arithmetic)
    defaulted = default_named_environment(text)
    if defaulted is not None:
        return default_refusal(*defaulted)
    return backtick_refusal(text)


def backtick_refusal(command: str) -> str | None:
    """later_text_refusal() for the text of each live backtick substitution,
    where `\\${NAME:=value}` is a live expansion (see nested_quoting())."""
    for body in nested_quoting(command)[1]:
        spend()
        scope = text_scope(body)
        # A text that does not split into words is still read as text.
        tokens, masked = (scope[0], scope[1]) if scope else ([], [])
        reason = later_text_refusal(body, tokens, masked)
        if reason is not None:
            return reason
    return None


def arithmetic_named_environment(tokens: list[str], masked: list[str]) -> tuple[str, str] | None:
    """The REFUSED_ENVIRONMENT name an arithmetic command `(( ... ))` or an
    arithmetic expansion `$(( ... ))` names, as (name, reach), or None.

    assigned_environment() reads the NAME=value word, and arithmetic with
    spaces round its operator writes none: `(( PATH = 1 ))` and `:
    $(( HOME = 1 ))` set the variable all the same, and HOME, PATH and the
    settings env are already exported, so the next git is looked up in a
    folder named 1 or reads a planted `.gitconfig`. The expression is read
    from its two opening parens to the parens that close them, and every
    whole name in it is tested, so a name that is only read (`(( PATH ))`)
    is refused as well, which only over-refuses. A single paren is a
    subshell, not arithmetic, and is not read here. A double-quoted
    expansion stays one word to the lexer and is read from the word.

    The operands of a number comparison in `[[ ]]` are arithmetic with no
    parens at all (#979): `[[ x=HOME=1 -eq 1 ]]` assigns HOME, so a `[[ ]]`
    holding -eq, -ne, -lt, -le, -gt or -ge has every name in it tested. A
    name a `$` expands (`[[ ${#PATH} -gt 0 ]]`) is only read and is dropped
    first (arithmetic_names()). `[[ -v a[i] ]]` evaluates the subscript, so
    that is read too. The other arithmetic with no parens, in expansions,
    subscripts and the legacy `$[ ... ]` expansion, is read by
    expansion_named_environment().
    """
    names: list[str] = []
    index = 0
    while index < len(tokens):
        spend()
        if masked[index] == "[[":
            close = index
            while close < len(tokens) and masked[close] != "]]":
                close += 1
            inside = tokens[index:close]
            if any(token in ARITHMETIC_COMPARISONS for token in inside):
                for token in inside:
                    names.extend(arithmetic_names(token))
            names.extend(v_subscript_names(inside))
        if masked[index] == "(" and index + 1 < len(tokens) and masked[index + 1] == "(":
            depth = 2
            index += 2
            while index < len(tokens) and depth:
                if masked[index] == "(":
                    depth += 1
                elif masked[index] == ")":
                    depth -= 1
                else:
                    names.extend(ARITHMETIC_NAME.findall(tokens[index]))
                index += 1
            continue
        if "$" in masked[index]:
            for body in WORD_ARITHMETIC.findall(tokens[index]):
                names.extend(ARITHMETIC_NAME.findall(body))
        index += 1
    return refused_environment_name(names)


def closing_index(text: str, start: int, opening: str, closing: str) -> int:
    """The index of the `closing` mark that matches the first `opening` at or
    after `start`, or the length of `text` when none does.

    A quoted or escaped mark neither opens nor closes. Operators, parens,
    blanks and newlines are read past, as bash reads past them inside a
    `${...}` or a subscript: `${x:1&&HOME++}` is one expansion.
    """
    depth = 0
    quote = ""
    index = start
    while index < len(text):
        char = text[index]
        if char == "\\" and quote != "'":
            index += 1
        elif quote:
            if char == quote:
                quote = ""
        elif char in "'\"":
            quote = char
        elif char == opening:
            depth += 1
        elif char == closing:
            depth -= 1
            if not depth:
                return index
        index += 1
    return len(text)


def nested_quoting(command: str) -> tuple[set[int], list[str]]:
    r"""The live `$` positions and the backtick texts, with the quoting of
    each `${...}` and `$(...)` level read on its own.

    mask_quotes() keeps one quote state, so in `"${x:-"'"${y:=z}"'"}"` it
    takes the `'` for the start of a single-quoted region, where bash reads
    it inside an inner pair of double quotes and expands `${y:=z}`. A `'` in
    a `${...}` that double quotes enclose is read as plain text, which can
    only over-refuse for the operators where bash does pair it.

    A backtick text ends at the first unescaped backtick, and bash drops the
    backslash of a `\$`, a `\``, a `\\` and, inside double quotes, a
    `\"` before it runs it, so each is returned as bash runs it.
    """
    live: set[int] = set()
    bodies: list[str] = []
    # One (closing mark, `'` is plain text) pair for each open level.
    levels: list[tuple[str, bool]] = []
    index = 0
    while index < len(command):
        closer, plain = levels[-1] if levels else ("", False)
        char = command[index]
        following = command[index + 1 : index + 2]
        if closer == "'":
            if char == "'":
                levels.pop()
        elif char == "\\":
            index += 1
        elif closer == "$'":
            if char == "'":
                levels.pop()
        elif char == "`":
            end = index + 1
            while end < len(command) and command[end] != "`":
                end += 2 if command[end] == "\\" else 1
            escaped = r'\\([$`\\"])' if plain else r"\\([$`\\])"
            bodies.append(re.sub(escaped, r"\1", command[index + 1 : end]))
            index = end
        elif char == "$" and following in ("{", "("):
            live.add(index)
            levels.append(("}", plain) if following == "{" else (")", False))
            index += 1
        elif char == "$" and following == "'" and not plain:
            levels.append(("$'", False))
            index += 1
        elif char == "$":
            live.add(index)
        elif char == '"':
            if closer == '"':
                levels.pop()
            else:
                levels.append(('"', True))
        elif char == "'" and not plain:
            levels.append(("'", False))
        elif char == "(" and closer == ")":
            levels.append((")", False))
        elif char == closer:
            levels.pop()
        index += 1
    return live, bodies


def live_dollars(command: str) -> set[int]:
    """The positions of each `$` that either quote reading takes as live."""
    masked = mask_quotes(command)
    return {index for index, char in enumerate(masked) if char == "$"} | nested_quoting(command)[0]


def arithmetic_operands(command: str) -> Iterator[str]:
    """The text bash reads as arithmetic in the command's expansions and
    array subscripts (#977), and in the legacy `$[ ... ]` expansion (#984).

    For every `${...}` with a live `$`, nested ones too: the subscript of
    its parameter (`${a[HOME=1]}`) and, for a substring, everything after
    the `:` (`HOME=1` for `${x:HOME=1}`, `0:HOME=1` for `${x:0:HOME=1}`).
    `${x:-y}`, `${x:=y}`, `${x:+y}` and `${x:?y}` are other expansions. And
    the subscript of an unquoted assignment: `a[HOME=1]=x`, `a[i]+=x` and
    `a=([HOME=1]=x)`. And the body of every `$[ ... ]` with a live `$`:
    bash still reads that older spelling of `$(( ... ))`, so `echo
    $[HOME=7]` assigns HOME as `$(( HOME = 7 ))` does.

    The command is read as text, not as the lexer's words: it splits an
    unquoted `${x:(HOME++)}` or `a[ HOME = 1 ]=x` that bash reads whole.
    Each is read to the mark that closes it, or to the end of the command
    when none does.
    """
    masked = mask_quotes(command)
    live = live_dollars(command)
    for opening in re.finditer(r"\$\{", command):
        spend()
        if opening.start() not in live:
            continue
        end = closing_index(command, opening.start(), "{", "}")
        inner = command[opening.end() : end]
        parameter = EXPANSION_PARAMETER.match(inner)
        if parameter is None:
            continue
        rest = inner[parameter.end() :]
        if rest.startswith("["):
            close = closing_index(rest, 0, "[", "]")
            yield rest[1:close]
            rest = rest[close + 1 :]
        if rest.startswith(":") and rest[1:2] not in NOT_SUBSTRING:
            yield rest[1:]
    for opening in re.finditer(r"\$\[", command):
        spend()
        if opening.start() not in live:
            continue
        end = closing_index(command, opening.start(), "[", "]")
        yield command[opening.end() : end]
    for opening in SUBSCRIPT_OPENING.finditer(masked):
        spend()
        bracket = opening.end() - 1
        close = closing_index(command, bracket, "[", "]")
        if command.startswith(ASSIGNMENT_OPERATORS, close + 1):
            yield command[bracket + 1 : close]


def expansion_named_environment(command: str) -> tuple[str, str] | None:
    """The REFUSED_ENVIRONMENT name that arithmetic_operands() finds, as
    (name, reach), or None."""
    for operand in arithmetic_operands(command):
        found = refused_environment_name(arithmetic_names(operand))
        if found is not None:
            return found
    return None


def descriptor_named_environment(command: str) -> tuple[str, str] | None:
    """The REFUSED_ENVIRONMENT name a `{name}>file` redirection assigns, as
    (name, reach), or None.

    bash puts the number of the descriptor it opens in the variable, so
    `exec {HOME}>/dev/null` sets HOME=10 and the next git reads
    `10/.gitconfig` from the checkout, with no NAME=value word (#990). Any
    command name carries it, `:` as well as exec, and the value outlives
    the call. The whole command is read, as the arithmetic readers read it.
    A `{HOME}>&-` only closes the descriptor HOME names, and is refused all
    the same, which only over-refuses.

    An array element takes the number too: `{PATH[0]}>f` assigns PATH, and
    bash evaluates the subscript as arithmetic, so `{a[HOME=7]}>f` assigns
    HOME. The subscript is read from the command itself, not the masked
    copy, since `{a["HOME=7"]}>f` does the same.
    """
    masked = mask_quotes(command)
    names: list[str] = []
    for found in DESCRIPTOR_VARIABLE.finditer(masked):
        spend()
        end = found.end()
        subscript = ""
        if masked.startswith("[", end):
            close = closing_index(command, end, "[", "]")
            subscript = command[end + 1 : close]
            end = close + 1
        if masked.startswith(("}<", "}>"), end):
            names.append(found[1])
            names.extend(arithmetic_names(subscript))
    return refused_environment_name(names)


def default_named_environment(command: str) -> tuple[str, str] | None:
    """The REFUSED_ENVIRONMENT name a `${name=value}` or `${name:=value}`
    expansion assigns, as (name, reach), or None.

    bash assigns the value when the name is unset (or, with the colon,
    empty), so `: ${BASH_ENV:=/tmp/x}; export BASH_ENV` puts it in the
    environment of every later command with no NAME=value word (#1078). The
    command is read as text, nested expansions and double-quoted ones too;
    an element (`${PATH[0]:=x}`) assigns its array. `${name:-value}`,
    `${name:+value}`, `${name:?value}` and `${name/=/x}` only read the name.
    """
    live = live_dollars(command)
    names: list[str] = []
    for opening in DEFAULTED_NAME.finditer(command):
        spend()
        if opening.start() not in live:
            continue
        end = opening.end()
        if command.startswith("[", end):
            end = closing_index(command, end, "[", "]") + 1
        if command.startswith((":=", "="), end):
            names.append(opening[1])
    return refused_environment_name(names)


def subscript_names(word: str) -> list[str]:
    """The names in the subscript of a word naming an array element."""
    element = SUBSCRIPTED_NAME.match(word)
    return [] if element is None else arithmetic_names(element[1])


def v_subscript_names(words: list[str]) -> list[str]:
    """The names in the subscript of every operand of a -v."""
    names: list[str] = []
    for option, operand in zip(words, words[1:]):
        if option == "-v":
            names.extend(subscript_names(operand))
    return names


def builtin_subscript_environment(words: list[str]) -> tuple[str, str] | None:
    """The REFUSED_ENVIRONMENT name in an array subscript a builtin
    evaluates, as (name, reach), or None.

    `unset 'a[HOME=1]'`, `read a[HOME=1]`, `printf -v a[HOME=1] x` and
    `test -v a[HOME=1]` each assign HOME, with the quotes or without.
    """
    words = [bare(word) for word in words]
    names: list[str] = []
    if words[:1] and words[0] in SUBSCRIPT_OPERAND_BUILTINS:
        for word in words[1:]:
            names.extend(subscript_names(word))
    elif words[:1] and words[0] in SUBSCRIPT_V_BUILTINS:
        names.extend(v_subscript_names(words))
        for word in words[1:]:
            if word.startswith("-v"):
                names.extend(subscript_names(word[2:]))
    return refused_environment_name(names)


def arithmetic_names(text: str) -> list[str]:
    """Every whole variable name in a piece of arithmetic text, less the
    ones a `$` expands: bash puts their value in place before the
    arithmetic runs, so `${#PATH}` or `$HOME` there is read, never
    assigned."""
    return ARITHMETIC_NAME.findall(EXPANDED_NAME.sub(" ", text))


def refused_environment_name(names: Iterable[str]) -> tuple[str, str] | None:
    """The first of `names` a REFUSED_ENVIRONMENT row matches, as (name,
    reach), or None."""
    for name in names:
        for pattern, reach in REFUSED_ENVIRONMENT:
            if fnmatch.fnmatchcase(name, pattern):
                return name, reach
    return None


def builtin_words(invocation: Invocation) -> list[str]:
    """The words of an invocation from the builtin it runs.

    command_words() steps over a wrapper's name but keeps its options, so
    `command -p read HOME` has `-p` as its first word and a reader that
    takes the first word as the builtin passed it (#979). Behind a
    wrapper, the option words in front are stepped over here. A wrapper's
    option that takes a value (`nice -n 5`) keeps the value in front, but
    only `command`, `builtin` and `time` run a builtin, and none of them
    takes one.
    """
    words = invocation.words
    if not invocation.wrapped:
        return words
    start = 0
    while start < len(words) and bare(words[start]).startswith("-"):
        start += 1
    return words[start:]


def attribute_option(words: list[str]) -> str | None:
    """The option word that gives a `declare`, `typeset` or `local` the -i
    (integer) or -n (nameref) attribute, or None.

    Every option word is read, a cluster too (`-gi`, `-in`), wherever it
    stands among the operands: bash stops at the first operand, so an
    option after one is not an option to it, and reading it as one only
    refuses more.
    """
    if not words or bare(words[0]) not in ATTRIBUTE_DECLARERS:
        return None
    for word in words:
        option = bare(word)
        if option.startswith("-") and ("i" in option or "n" in option):
            return option
    return None


def let_named_environment(words: list[str]) -> tuple[str, str] | None:
    """The REFUSED_ENVIRONMENT name in the operands of a `let`, as (name,
    reach), or None.

    Each of let's operands is an arithmetic expression, and one with no
    space in it is one word: `let x=HOME=1` and `let n=1 m=HOME=1` assign
    HOME, though the word's first name is x or n, all assigned_environment()
    reads (#979).
    """
    if not words or bare(words[0]) != "let":
        return None
    return refused_environment_name(name for word in words for name in arithmetic_names(word))


def attribute_named_environment(
    words: list[str], tokens: list[str]
) -> tuple[str, str, str] | None:
    """The declaring option, the REFUSED_ENVIRONMENT name and its reach, as
    (option, name, reach), when `words` is a `declare`, `typeset` or `local`
    giving the integer or reference attribute and `tokens` name one; else
    None.

    The attribute changes what a later plain assignment does, in any later
    command of the string: after `declare -i n`, `n=HOME=1` is arithmetic,
    and after `declare -n r=HOME`, `r=/tmp` assigns HOME. So every name in
    the whole command is tested, as the arithmetic reader tests every name
    in `(( ))`, less the ones a `$` expands (#977). Only this command string
    is read: the shell outlives a call, so an attribute declared in one call
    and used in the next is not seen, and the refusal reaches no further
    than one command.
    """
    option = attribute_option(words)
    if option is None:
        return None
    named = refused_environment_name(name for token in tokens for name in arithmetic_names(token))
    if named is None:
        return None
    return option, named[0], named[1]


def env_split_escape(token: str) -> str | None:
    """The backslash escape in an `env -S`/`--split-string` argument this
    scan does not parse, or None.

    env's own splitting language treats a backslash specially before its
    own word split ever runs: `\\_` is a space that still separates two
    words the way an unescaped one does (documented for a shebang line,
    where runs of whitespace collapse to one before env ever sees them),
    `\\ ` (backslash space) folds the space it precedes into the word
    instead of splitting on it, and `\\c`, `\\#`, `\\$`, a quote and the
    control-character spellings (`\\n`, `\\t`, ...) each rewrite the string
    before that split runs too. word.split() in assigned_environment()
    only recognises the whitespace already sitting in the token, so
    `env -S'FOO=x\\_GIT_EXTERNAL_DIFF=./evil\\_git diff'` -- which env
    itself splits into `FOO=x`, `GIT_EXTERNAL_DIFF=./evil`, `git` and
    `diff` -- arrives at word.split() as one merged piece whose assigned
    name is only `FOO`, and the refused row never fires while the git
    invocation env actually runs carries the driver. Every spelling
    env_split_string_value() reads carries the same risk, clustered and
    abbreviated ones included.

    Implementing env's splitting language is not attempted here: a split
    string carrying a backslash is refused outright instead, since a name
    this scan cannot see split out is a name it cannot clear.
    """
    word = bare(token)
    split_value = env_split_string_value(word)
    if split_value is None:
        return None
    return split_value if "\\" in split_value else None


def denied_read_shape(path: str) -> bool:
    """Does this path's basename carry one of the Read(...) deny shapes?"""
    return any(
        fnmatch.fnmatchcase(path.rsplit("/", 1)[-1], shape)
        for shape in DENIED_READ_SHAPES
    )


def shellcheck_arguments(
    invocation: Invocation, program: str = "shellcheck"
) -> list[tuple[str, str]]:
    """The words a `shellcheck` invocation receives, each with its twin.
    (`program` names another linter whose words are read the same way.)

    Everything after the word naming shellcheck is returned, which is where
    gated_prefix() found the name -- behind a wrapper that may be its own
    options (`command -p shellcheck x`). The masked twin travels with the
    word so a check that has to know what bash would quote can read it: shlex
    hands back the same `*.sh` for `'*.sh'`.
    """
    for position, token in enumerate(invocation.words):
        if bare(token).rsplit("/", 1)[-1] == program:
            return list(
                zip(
                    invocation.words[position + 1 :],
                    invocation.twins[position + 1 :],
                    strict=True,
                )
            )
    return []


def reading_redirections(
    segment: list[str], twins: list[str]
) -> list[tuple[str, str]]:
    """The targets of the redirections in `segment` that open a path for
    reading, each with its masked twin.

    Only a bare `<` (with or without a descriptor: `<f`, `0<f`) opens a
    path. `<<` reads a here-document, `<<<` a here-string, and `<&` and `<>`
    duplicate or open read-write, which writing_redirection() already
    refuses. A here-string's word is content, not a path, and cannot name a
    file without a substitution, which is refused before this runs -- except
    as the target of a `source` line in that content, which only
    `shellcheck --check-sourced` prints, and that option is refused on its
    own (see shellcheck_check_sourced()).
    """
    targets: list[tuple[str, str]] = []
    for index, token in enumerate(segment):
        if token != "<" or index + 1 >= len(segment):
            continue
        targets.append((segment[index + 1], twins[index + 1]))
    return targets


def unsafe_reading_redirection(
    segment: list[str], twins: list[str]
) -> str | None:
    """The first input-redirection target in `segment` that could hand a
    denied file to the command, or None.

    The target must stay inside the checkout, carry none of the deny shapes,
    and be spelled out (no brace, no leading `~`, no glob -- bash refuses an
    ambiguous redirect itself, but a glob naming exactly one denied file is
    not ambiguous). `/dev/null` is exempt: it has nothing to print back, and
    `</dev/null` is how a session says it has no stdin.
    """
    for target, twin in reading_redirections(segment, twins):
        if unsafe_reading_target(target, twin):
            return target
    return None


def unsafe_reading_target(target: str, twin: str) -> bool:
    """Could an input redirection from `target` hand a command a denied file?

    The rules unsafe_reading_redirection() applies to each target: anything
    but `/dev/null` must stay inside the checkout, carry none of the deny
    shapes, and be spelled out.
    """
    if target == "/dev/null":
        return False
    return (
        brace_would_expand(target)
        or twin.startswith("~")
        or any(char in twin for char in GLOB)
        or unsafe_operand(target)
        or denied_read_shape(target)
    )


def shellcheck_refusal(
    invocation: Invocation, segment: list[str], twins: list[str]
) -> str | None:
    """Why this shellcheck invocation must not run, or None.

    Everything here is refused by default: a word the scan does not recognise
    as an option is treated as a path and checked, so an option this list
    forgets costs a refused lint run rather than an unwatched read.

    `--check-sourced` (`-a`) is refused whatever the operands are: the file
    it prints is the one a `source` directive names, which a here-string can
    supply without any operand naming a file at all.

    A `-` operand makes ShellCheck read standard input, and `shellcheck - <
    .env` prints the file back exactly as `shellcheck ./.env` would, so the
    target of an input redirection is checked as an operand: it must stay
    inside the checkout, carry none of the deny shapes, and be spelled out
    (no brace, no leading `~`, no glob -- bash refuses an ambiguous redirect
    itself, but a glob naming exactly one denied file is not ambiguous).
    """
    target = unsafe_reading_redirection(segment, twins)
    if target is not None:
        return (
            f"<{target} feeds shellcheck a file on standard input, and shellcheck "
            "prints the source line above every diagnostic it reports, so a "
            "redirection from a file that leaves the checkout, or that carries "
            "one of the shapes the Read(./cosign.key), Read(./.env) and "
            "Read(**/*.pem) deny rules in .claude/settings.json name, prints that "
            "file back exactly as naming it as an operand would; redirect from a "
            "script inside the checkout, spelled out in full"
        )
    skip_value = False
    for token, twin in shellcheck_arguments(invocation):
        if skip_value:
            skip_value = False
            continue
        if brace_would_expand(token) or twin.startswith("~"):
            return (
                f"{token} is not the word shellcheck would receive -- bash rewrites it "
                "first, expanding a brace into several words and an unquoted leading ~ "
                "into a home directory outside the checkout -- and this gate reads words "
                "as typed, so the path it checked would not be the path shellcheck "
                "opened; spell every path out in full, relative to the checkout (a "
                "glob is expanded here and each file it names is checked)"
            )
        if token in SHELLCHECK_VALUE_OPTIONS:
            skip_value = True
            continue
        if shellcheck_check_sourced(token):
            return (
                f"{token} is shellcheck's --check-sourced (-a), which reports the "
                "diagnostics it finds in a file a `source` or `.` directive of the "
                "linted script pulls in, with the source line printed above each; "
                "that file is never an operand, so the operand scan cannot see it, "
                "and `shellcheck -s bash -x -a - <<< 'source ./.env'` prints every "
                "NAME=value line of the .env back past the Read(./.env) deny rule in "
                ".claude/settings.json with nothing but a here-string on the command "
                "line. -x on its own follows a source directive only to resolve names "
                "and reports nothing from the file it follows into, so it is "
                "unaffected; drop --check-sourced (-a), and lint the sourced script "
                "by name if its own diagnostics are wanted"
            )
        if token == "-" or token.startswith("-"):
            continue
        candidates = [token]
        if any(char in twin for char in GLOB) and not unsafe_operand(token):
            # Matching nothing leaves the pattern as the word bash passes on,
            # which shellcheck then fails to open; that is the literal, and it
            # is checked as one.
            candidates = sorted(glob.glob(token)) or [token]
        for candidate in candidates:
            if unsafe_operand(candidate) or denied_read_shape(candidate):
                return (
                    f"{candidate} is a path shellcheck would print back: it prints the "
                    "source line above every diagnostic it reports, so an operand that "
                    "leaves the checkout, or that carries one of the shapes the "
                    "Read(./cosign.key), Read(./.env) and Read(**/*.pem) deny rules in "
                    ".claude/settings.json name, hands the file's own lines to the model "
                    "-- every unexported NAME=value line of a .env, the base64 body of a "
                    "signing key -- past rules that gate the Read tool and say nothing "
                    "about what an allow-listed Bash command opens; lint this "
                    "repository's own scripts instead"
                )
    return None


def shellcheck_check_sourced(token: str) -> bool:
    """Does this shellcheck word turn on `--check-sourced` (`-a`)?

    The long option in any prefix ShellCheck accepts for it (`--ch` and up),
    or `a` as an option letter of a short cluster -- read a letter at a time,
    stopping at a letter whose value takes the rest of the word, so `-xa` and
    `-ax` count and `-sa` (`-s a`) does not.
    """
    if token.startswith("--"):
        name = token.split("=", 1)[0]
        return len(name) >= len("--ch") and SHELLCHECK_CHECK_SOURCED.startswith(name)
    if not token.startswith("-") or token == "-":
        return False
    for letter in token[1:]:
        if letter == "a":
            return True
        if letter in SHELLCHECK_CLUSTER_VALUE_LETTERS:
            return False
    return False


# hadolint's short options that take no value. Any other letter in a short
# word is read as one that does, and the rest of the word as its value (`-c`
# takes the config file: `-c.env` and `-Vc.env` name it).
HADOLINT_FLAG_LETTERS = "hvV"


def hadolint_paths(token: str) -> list[str]:
    """The parts of one hadolint word that could name a file it opens.

    A word that is not an option is an operand, or the value of the option
    before it: either way it is read as a path, which can only over-refuse
    (`--ignore DL3008` and `-f tty` name nothing outside the checkout). An
    option's value written into the same word (`--config=.env`, `-c.env`) is
    read the same way. A lone `-` is standard input, which
    unsafe_reading_redirection() reads instead.
    """
    if token == "-":
        return []
    if token.startswith("--"):
        return [token.split("=", 1)[1]] if "=" in token else []
    if token.startswith("-"):
        rest = token[1:].lstrip(HADOLINT_FLAG_LETTERS)
        return [rest[1:]] if len(rest) > 1 else []
    return [token]


def hadolint_refusal(
    invocation: Invocation, segment: list[str], twins: list[str]
) -> str | None:
    """Why this hadolint invocation must not run, or None.

    hadolint does not print the source line of a parse error, but it echoes
    the unexpected input at the error position: one character at the pinned
    v2.15.1, possibly more from a newer parser. A file that is not a
    Dockerfile therefore has the start of its first line that is not an
    instruction printed back (the first character of a token file or a
    `.env`), and how much is the parser's to decide. Every word that
    could name a file, and every input-redirection target (`hadolint - <
    .env`), is held to shellcheck's rule: inside the checkout, none of the
    deny shapes, spelled out (a glob is expanded here and each file checked).
    """
    target = unsafe_reading_redirection(segment, twins)
    if target is not None:
        return (
            f"<{target} feeds hadolint a file on standard input, and hadolint echoes "
            "the unexpected input where it cannot parse the first line (one character "
            "at the pinned version, possibly more from a newer parser), so a "
            "redirection from a file that leaves the checkout, or that carries one "
            "of the shapes the Read(./cosign.key), Read(./.env) and Read(**/*.pem) "
            "deny rules in .claude/settings.json name, prints the start of that file "
            "back; redirect from a Containerfile inside the checkout, spelled out in "
            "full"
        )
    for token, twin in shellcheck_arguments(invocation, "hadolint"):
        if brace_would_expand(token) or twin.startswith("~"):
            return (
                f"{token} is not the word hadolint would receive -- bash rewrites it "
                "first, expanding a brace into several words and an unquoted leading ~ "
                "into a home directory outside the checkout -- and this gate reads words "
                "as typed, so the path it checked would not be the path hadolint "
                "opened; spell every path out in full, relative to the checkout"
            )
        for path in hadolint_paths(token):
            candidates = [path]
            if path == token and any(char in twin for char in GLOB) and not unsafe_operand(path):
                candidates = sorted(glob.glob(path)) or [path]
            for candidate in candidates:
                if unsafe_operand(candidate) or denied_read_shape(candidate):
                    return (
                        f"{candidate} is a path hadolint would print part of: a parse "
                        "error echoes the unexpected input at the first line that is "
                        "not a Dockerfile instruction (one character at the pinned "
                        "version, possibly more from a newer parser), so an operand or "
                        "option value that "
                        "leaves the checkout, or that carries one of the shapes the "
                        "Read(./cosign.key), Read(./.env) and Read(**/*.pem) deny rules in "
                        ".claude/settings.json name, hands the start of the file -- the "
                        "start of a token or of a .env value -- to the "
                        "model; lint this repository's own Containerfiles instead"
                    )
    return None


# The options that tell `just` which file to parse. `--fmt --check` prints the
# source line of the first parse error it hits, so the file these name is read
# back to the model a line at a time: `-f` and `--justfile` in all three
# spellings bash hands over (separate word, `=`, attached to the short form),
# and `-d`/`--working-directory`, which names the directory `just` then searches
# for a `justfile` of its own.
JUST_PATH_OPTIONS = frozenset({"-f", "--justfile", "-d", "--working-directory"})

# The two short options above, by letter, and every other short option of
# just that takes a value. clap bundles short options into one word the way
# git does, so `-uf.env` is `-u -f .env`: the walk in just_path_values()
# reads letters as options until the first value-taking one, and the rest of
# the word (or the next word) is that option's value. `-l` takes an optional
# value, which clap reads out of the rest of the word just the same.
JUST_PATH_LETTERS = frozenset("fd")
JUST_VALUE_LETTERS = frozenset("fdFEcsl")

# `--justfile-name NAME` has just search the working directory and then every
# directory above it for a justfile called NAME, so the value is not a path
# the checkout bounds: `--justfile-name .env` parses the `.env` and
# `--justfile-name .netrc` reaches a home directory the checkout sits under.
# Nothing here uses it, so it is refused in both spellings clap accepts; clap
# takes no abbreviation of a long option (`--justf` is an error).
JUST_NAME_OPTION = "--justfile-name"


def just_path_values(invocation: Invocation) -> list[tuple[str, str]]:
    """The paths a `just --fmt --check` invocation would open, with their twins.

    Every spelling of `-f`/`--justfile`/`-d`/`--working-directory` bash passes
    through: the value as a separate word, `--justfile=PATH`, `-fPATH`
    attached to the short form, and the short form at the end of a cluster
    (`-uf PATH`, `-uf.env`) -- see JUST_VALUE_LETTERS. Positional words are recipe arguments rather
    than paths and are left alone -- `--fmt` runs no recipe.
    """
    values: list[tuple[str, str]] = []
    words: list[tuple[str, str]] = []
    for position, token in enumerate(invocation.words):
        if bare(token).rsplit("/", 1)[-1] == "just":
            words = list(
                zip(
                    invocation.words[position + 1 :],
                    invocation.twins[position + 1 :],
                    strict=True,
                )
            )
            break
    expect_value = False
    for token, twin in words:
        if expect_value:
            expect_value = False
            values.append((token, twin))
            continue
        if token in JUST_PATH_OPTIONS:
            expect_value = True
            continue
        if "=" in token and token.split("=", 1)[0] in JUST_PATH_OPTIONS:
            index = token.index("=") + 1
            values.append((token.split("=", 1)[1], twin[index:]))
            continue
        if len(token) > 1 and token[0] == "-" and token[1] != "-":
            for index in range(1, len(token)):
                letter = token[index]
                if letter not in JUST_VALUE_LETTERS:
                    continue
                if letter in JUST_PATH_LETTERS:
                    if index + 1 < len(token):
                        values.append((token[index + 1 :], twin[index + 1 :]))
                    else:
                        expect_value = True
                break
    return values


def just_name_option(invocation: Invocation) -> str | None:
    """The first word of a `just` invocation that spells JUST_NAME_OPTION,
    detached or with `=VALUE` attached, or None."""
    for token in invocation.words:
        if token.split("=", 1)[0] == JUST_NAME_OPTION:
            return token
    return None


def just_refusal(
    invocation: Invocation, segment: list[str], twins: list[str]
) -> str | None:
    """Why this `just --fmt --check` invocation must not run, or None.

    `just` reports a parse error with the offending source line printed under
    it, so `just --fmt --check --justfile ./.env` prints that file's first
    `NAME=value` line, value included, past the `Read(./.env)` deny rule --
    leading comments and blank lines parse, so the line it reaches is the
    first one that carries a secret rather than a header. A `-` or
    `/dev/stdin` justfile reads standard input, so the target of an input
    redirection is checked the way shellcheck_refusal() checks one.
    """
    name_option = just_name_option(invocation)
    if name_option is not None:
        return (
            f"{name_option} has just search the working directory and every "
            "directory above it for a justfile of that name, and `--fmt --check` "
            "prints the line it could not parse back -- `--justfile-name .env` "
            "prints the first NAME=value line of the .env past the Read(./.env) "
            "deny rule, and a name like .netrc reaches files above the checkout; "
            "format this repository's own justfiles, named with -f or --justfile"
        )
    target = unsafe_reading_redirection(segment, twins)
    if target is not None:
        return (
            f"<{target} feeds `just --fmt --check` a file on standard input, which "
            "it parses as a justfile and prints the offending source line back "
            "from -- `just --fmt --check --justfile /dev/stdin < ./.env` and "
            "`-f -` both print the line the Read(./cosign.key), Read(./.env) and "
            "Read(**/*.pem) deny rules exist to keep out of the transcript; format "
            "a justfile inside the checkout, named as a path"
        )
    for token, twin in just_path_values(invocation):
        if brace_would_expand(token) or twin.startswith("~"):
            return (
                f"{token} is not the word just would receive -- bash rewrites it first, "
                "expanding a brace into several words and an unquoted leading ~ into a "
                "home directory outside the checkout -- and this gate reads words as "
                "typed, so the path it checked would not be the path just opened; "
                "spell every path out in full, relative to the checkout"
            )
        candidates = [token]
        if any(char in twin for char in GLOB) and not unsafe_operand(token):
            candidates = sorted(glob.glob(token)) or [token]
        for candidate in candidates:
            if (
                candidate in {"-", "/dev/stdin"}
                or candidate.startswith("/dev/fd/")
                or unsafe_operand(candidate)
                or denied_read_shape(candidate)
            ):
                return (
                    f"{candidate} is a path just would print back: `--fmt --check` "
                    "reports a parse error with the source line under it, so a justfile "
                    "that leaves the checkout, that is read from standard input, or "
                    "that carries one of the shapes the Read(./cosign.key), "
                    "Read(./.env) and Read(**/*.pem) deny rules in "
                    ".claude/settings.json name, hands that file's own line to the "
                    "model -- the first NAME=value line of a .env arrives whole, value "
                    "included -- past rules that gate the Read tool and say nothing "
                    "about what an allow-listed Bash command opens; format this "
                    "repository's own justfiles instead"
                )
    return None


def writing_redirection(segment: list[str]) -> str | None:
    """The first redirection in `segment` that opens a path for writing,
    spelled as typed with its descriptor, or None."""
    for index, token in enumerate(segment):
        if not REDIRECTION.match(token):
            continue
        target = segment[index + 1] if index + 1 < len(segment) else ""
        if not redirection_writes_a_path(token, target):
            continue
        descriptor = (
            segment[index - 1]
            if index > 0 and DESCRIPTOR.match(segment[index - 1])
            else ""
        )
        return f"{descriptor}{token}{target}"
    return None


# The reserved words that open a compound command bash can redirect as a
# whole, and the word that closes each. A `{` and a `(` open one too; they
# are read as tokens in grouped_redirection() rather than through this table.
COMPOUND_OPENERS = frozenset({"if", "for", "while", "until", "select", "case"})
COMPOUND_CLOSERS = {
    "fi": frozenset({"if"}),
    "done": frozenset({"for", "while", "until", "select"}),
    "esac": frozenset({"case"}),
}
# The kind of a `for` or `select` loop whose body is `{ ...; }` in place of
# `do ...; done`, so a `}` ends it: `for i in 1 2; { git log -1; }`.
BRACE_LOOP = "for {"
# The words after which the next word still stands where a command name
# does: `if`, `while` and `until` start their condition, `then`, `do`,
# `else` and `elif` their body, `!` and `time` the pipeline they lead, and
# `coproc` (after its NAME, if one is given) the command it starts.
GROUP_COMMAND_WORDS = LEADING_RESERVED_WORDS | {"time"}
# What ends one case clause; the next word is a pattern, not a command.
CASE_SEPARATORS = frozenset({";;", ";&", ";;&"})
# The gated commands that read standard input and print a line of it back,
# so an input redirection on them is refused (shellcheck_refusal(),
# hadolint_refusal() and just_refusal() read it for these; a listed git
# subcommand is read in typed_refusal()).
STDIN_READING_PREFIXES = frozenset(
    {("shellcheck",), ("hadolint",), ("just", "--fmt", "--check")}
)


class _Group:
    """One open compound command, for grouped_redirection().

    `kind` is the word or token that opened it (`{`, `(`, `if`, `for`,
    `case` and so on), or `$(` for a command or process substitution, which
    is tracked so its `)` is not read as the end of a subshell. `writes` and
    `reads` record whether a gated command inside it is held to the write
    rule and to the input rule, and `gated` names the first such command.
    `state` is a case statement's place: `head` before its `in`, `pattern`
    where a pattern stands, `body` inside a clause. `function` names the
    shell function whose body the group is, or is empty. `body` is where the
    part a loop repeats starts: the `do` or `{` of a `for` or `select`, once
    it is read, and `start` for every other group.
    """

    __slots__ = ("kind", "start", "body", "writes", "reads", "gated", "state", "function")

    def __init__(self, kind: str, start: int) -> None:
        self.kind = kind
        self.start = start
        self.body = start
        self.writes = False
        self.reads = False
        self.gated = ""
        self.state = "head"
        self.function = ""


def group_charges(
    tokens: list[str],
    masked: list[str],
    raws: list[str],
    functions: dict[str, tuple[bool, bool, str]] | None = None,
    depth: int = 0,
) -> list[tuple[bool, bool, str]]:
    """Per token, whether the command it belongs to is held to the write rule
    and to the input rule for a redirection on it, and the command's name.

    These are the rules typed_refusal() applies to a redirection written on
    the command itself: every gated prefix and every git invocation not read
    as an unlisted subcommand refuses a redirection that writes a path
    (writing_redirection()); a listed git invocation, shellcheck and `just
    --fmt --check` refuse an input redirection that could hand them a denied
    file (unsafe_reading_redirection()). A call of a shell function in
    `functions` carries the charge of the gated command its body runs
    (#1045), and an `eval` carries the charge of every command its text runs
    (eval_charge(), #1050). `depth` counts the evals this text sits inside.
    """
    charges: list[tuple[bool, bool, str]] = [(False, False, "")] * len(tokens)
    for positions in segment_positions(tokens, masked):
        invocation = command_words(
            [tokens[index] for index in positions],
            [masked[index] for index in positions],
            [raws[index] for index in positions],
        )
        prefix = gated_prefix(invocation)
        listed_git = (
            git_arguments(invocation) is not None and not unlisted_git_subcommand(invocation)
        )
        writes = prefix is not None or listed_git
        reads = listed_git or prefix in STDIN_READING_PREFIXES
        name = " ".join(prefix) if prefix is not None else "git"
        if not (writes or reads) and functions and invocation.words:
            writes, reads, name = functions.get(invocation.words[0], (False, False, ""))
        if not (writes or reads):
            writes, reads, name = eval_charge(builtin_words(invocation), functions or {}, depth)
        if not (writes or reads):
            continue
        for index in positions:
            charges[index] = (writes, reads, name)
    return charges


def eval_scope(
    words: list[str], depth: int = 0
) -> tuple[list[str], list[str], list[str]] | None:
    """The text `words` hands eval to run, as (tokens, masked, raws), or None
    when `words` is not an eval or its text cannot be matched to its words
    (typed_refusal() refuses that text on its own)."""
    for text, tokens, masked, _ in evaluated_commands(words, depth):
        raws = raw_words(text)
        return (
            (tokens, masked, raws if len(raws) == len(tokens) else tokens)
            if len(tokens) == len(masked)
            else None
        )
    return None


def eval_charge(
    words: list[str], functions: dict[str, tuple[bool, bool, str]], depth: int = 0
) -> tuple[bool, bool, str]:
    """The charge an `eval` carries for a redirection written on it: the
    rules of every gated command its text runs, and the first one's name.

    bash opens a redirection written on eval before eval reads its text, and
    every command the text runs inherits it, as the commands inside a group
    do: `eval git diff HEAD >.env` and `eval 'git log --stdin' <.env`
    truncate or print the file exactly as the plain forms do (#1050). A call
    of a function in `functions` and an eval inside the text are charged
    too, down to EVAL_DEPTH_LIMIT.
    """
    scope = eval_scope(words, depth)
    if scope is None:
        return (False, False, "")
    charges = group_charges(*scope, functions, depth + 1)
    return (
        any(writes for writes, _, _ in charges),
        any(reads for _, reads, _ in charges),
        next((name for _, _, name in charges if name), ""),
    )


def grouped_redirection(
    tokens: list[str], masked: list[str], raws: list[str]
) -> tuple[str, str, str, str] | None:
    """A redirection written after the end of a compound command that holds a
    gated command, which the rule for that command refuses, or None.

    bash applies a redirection written after `}`, the `)` of a subshell,
    `fi`, `done` or `esac` to every command inside the group it ends, so `{
    git diff HEAD; } >.env` truncates the file and `( git log --stdin ) <.env`
    prints its first line, exactly as the refused plain forms do (#1019). The
    segments typed_refusal() reads put that redirection in a command of its
    own with no git in it, so it is charged here instead: a stack of the
    groups open at each token, each marked once a gated command runs inside
    it (a substitution inside a group marks it too, since the group's
    streams are its streams as well), and on a closer the words up to the
    next operator are read with the rule the commands inside would apply.

    Returned as (kind, redirection, closer, gated name), `kind` being
    `write` or `read`. A `$(...)`, `<(...)` or `>(...)` is not a group: the
    redirection after its `)` belongs to the command around it, which is
    read on its own. A reserved word counts only where a command name
    stands and typed without quotes, as bash reads it, and a case pattern's
    `)` (or its optional leading `(`) opens and closes nothing.

    A shell function is a group too: bash applies a redirection written on
    a call of the function to every command its body runs, so `f() { git
    diff HEAD; }; f >.env` truncates the file as the plain form does
    (#1045). Each pass records the functions whose body holds a gated
    command, and a call of one is charged with that command, so the next
    pass also charges a function that calls it, whichever was defined
    first. Such a call comes back with `kind` `call write` or `call read`
    and the function's name in place of the closer. An `eval` is a group of
    the commands its text runs, so a redirection written on it comes back
    as `eval write` or `eval read` with `eval` in place of the closer, and a
    call in its text of a function defined before it is charged as a typed
    one is (#1050). A function defined in an eval's text is defined in this
    shell, so it is recorded as a typed definition is and a call of it after
    the eval is charged the same way: `eval 'f() { git diff HEAD; }'; f
    >.env` truncates the file as the plain form does (#1052).
    """
    functions: dict[str, tuple[bool, bool, str]] = {}
    while True:
        # Each pass resolves one more link of a chain of functions, and a chain
        # defined inside one eval's text takes a single outer token, so the
        # number of passes is not bounded by the tokens (#1053). A pass only
        # adds to what is known (see _merge_functions()), so the loop ends once
        # a pass finds nothing new; spend() ends it early on a command crafted
        # to keep it reading.
        spend()
        found, defined = _grouped_scan(tokens, masked, raws, functions)
        if found is not None:
            return found
        merged = _merge_functions(functions, defined)
        if merged == functions:
            return None
        functions = merged


def _merge_functions(
    known: dict[str, tuple[bool, bool, str]],
    defined: dict[str, tuple[bool, bool, str]],
) -> dict[str, tuple[bool, bool, str]]:
    """`known` with what a pass of _grouped_scan() defined added to it.

    A function's charge only gains: it writes or reads once any pass found it
    do so, and keeps the gated name first found. That makes each pass's result
    a superset of the last over a set of names the command fixes, so
    grouped_redirection() cannot loop for ever.
    """
    merged = dict(known)
    for name, (writes, reads, gated) in defined.items():
        old_writes, old_reads, old_gated = merged.get(name, (False, False, ""))
        merged[name] = (old_writes or writes, old_reads or reads, old_gated or gated)
    return merged


def _function_call_redirection(
    tokens: list[str],
    masked: list[str],
    raws: list[str],
    functions: dict[str, tuple[bool, bool, str]],
    depth: int = 0,
) -> tuple[str, str, str, str] | None:
    """A redirection written on a call of a function in `functions` that the
    rule for the gated command its body runs refuses, or None (#1045).

    An `eval` is read the same way (#1050): a redirection written on the
    eval itself is held to the rules of the commands its text runs
    (eval_charge()), and comes back as `eval write` or `eval read` with
    `eval` in place of the function's name; and its text is read for a
    call of a function defined before it, since eval runs the text in this
    shell, where `f() { git diff HEAD; }; eval 'f >.env'` finds f.
    """
    for positions in segment_positions(tokens, masked):
        spend()
        run = [tokens[index] for index in positions]
        run_twins = [masked[index] for index in positions]
        invocation = command_words(run, run_twins, [raws[index] for index in positions])
        name, kind = (invocation.words or [""])[0], "call"
        if name in functions:
            writes, reads, gated = functions[name]
        else:
            words = builtin_words(invocation)
            scope = eval_scope(words, depth)
            if scope is None:
                continue
            inner = _function_call_redirection(*scope, functions, depth + 1)
            if inner is not None:
                return inner
            writes, reads, gated = eval_charge(words, functions, depth)
            name, kind = "eval", "eval"
        if writes:
            written = writing_redirection(run)
            if written is not None:
                return (f"{kind} write", written, name, gated)
        if reads:
            target = unsafe_reading_redirection(run, run_twins)
            if target is not None:
                return (f"{kind} read", f"<{target}", name, gated)
    return None


def _grouped_scan(
    tokens: list[str],
    masked: list[str],
    raws: list[str],
    functions: dict[str, tuple[bool, bool, str]],
    depth: int = 0,
    spans: list[tuple[_Group, int]] | None = None,
) -> tuple[tuple[str, str, str, str] | None, dict[str, tuple[bool, bool, str]]]:
    """One pass of grouped_redirection() with the gated functions already
    known: what it refuses, and the gated functions this pass defines.

    The text of each `eval` is read for definitions too, down to
    EVAL_DEPTH_LIMIT, since eval runs it in this shell (#1052). `depth`
    counts the evals this text sits inside. Each group this text itself closes
    is added to `spans`, when it is given, with the index of its closer.
    """
    defined: dict[str, tuple[bool, bool, str]] = {}
    called = _function_call_redirection(tokens, masked, raws, functions, depth)
    if called is not None:
        return called, defined
    for positions in segment_positions(tokens, masked):
        spend()
        invocation = command_words(
            [tokens[index] for index in positions],
            [masked[index] for index in positions],
            [raws[index] for index in positions],
        )
        scope = eval_scope(builtin_words(invocation), depth)
        if scope is not None:
            defined.update(_grouped_scan(*scope, functions, depth + 1)[1])
    charges = group_charges(tokens, masked, raws, functions, depth)
    stack: list[_Group] = []
    command = True  # does the next word stand where a command name does?
    function_name = False
    defining = ""  # the function whose body the next group opened is
    time_options = False  # is the word just read `time`, or its `-p` option?
    index = 0
    while index < len(tokens):
        spend()
        token, twin, raw = tokens[index], masked[index], raws[index]
        after_time, time_options = time_options, False
        writes, reads, name = charges[index]
        if writes or reads:
            for group in stack:
                group.writes = group.writes or writes
                group.reads = group.reads or reads
                group.gated = group.gated or name
        closed: _Group | None = None
        top = stack[-1] if stack else None
        # The `for` or `select` whose body has not started yet.
        header = (
            top
            if top is not None and top.kind in LOOP_ASSIGNERS and top.body == top.start
            else None
        )
        if twin == "(":
            if top is not None and top.kind == "case" and top.state == "pattern":
                pass  # a case pattern's optional opening paren
            elif index > 0 and masked[index - 1].endswith("$") and not is_operator(masked[index - 1]):
                stack.append(_Group("$(", index))
            else:
                stack.append(_Group("(", index))
                if defining and not (index + 1 < len(tokens) and masked[index + 1] == ")"):
                    stack[-1].function, defining = defining, ""
            command = True
        elif twin in PROCESS_SUBSTITUTION:
            stack.append(_Group("$(", index))
            command = True
        elif twin == ")":
            if top is not None and top.kind in ("(", "$("):
                stack.pop()
                # `for ((...)) {`: the loop's body may follow with no separator.
                command = (
                    bool(stack) and stack[-1].kind == "for" and top.start == stack[-1].start + 1
                )
                if top.kind == "(":
                    if top.start == index - 1:
                        # `name()`: a function's compound body follows.
                        command = True
                        if index >= 2 and not is_operator(masked[index - 2]):
                            defining = raws[index - 2]
                    else:
                        closed = top
            elif top is not None and top.kind == "case":
                top.state = "body"
                command = True
            else:
                command = False
        elif is_operator(twin) and twin not in ("{", "}"):
            if twin in CASE_SEPARATORS and top is not None and top.kind == "case":
                top.state = "pattern"
            command = True
        elif REDIRECTION.match(twin):
            index += 2  # the operator and its target; the command position holds
            time_options = after_time
            continue
        elif DESCRIPTOR.match(token) and index + 1 < len(tokens) and REDIRECTION.match(masked[index + 1]):
            time_options = after_time  # the descriptor of the redirection that follows
        elif top is not None and top.kind == "case" and top.state != "body":
            if raw == "in" and top.state == "head":
                top.state = "pattern"
            elif raw == "esac" and top.state == "pattern":
                closed = stack.pop()
            command = False
        elif header is not None and index == header.start + 1:
            command = True  # the loop's name: `for i do` and `for i {` go on to the body
        elif function_name:
            function_name = False
            defining = raw
            command = True
        elif command and raw == "{" and header is not None:
            header.kind, header.body = BRACE_LOOP, index
        elif command and raw == "{":
            stack.append(_Group("{", index))
            if defining:
                stack[-1].function, defining = defining, ""
        elif command and raw == "}":
            closed = _pop_group(stack, frozenset({"{", BRACE_LOOP}))
            command = False
        elif command and raw in COMPOUND_OPENERS:
            stack.append(_Group(raw, index))
            if defining:
                stack[-1].function, defining = defining, ""
            command = raw in ("if", "while", "until")
        elif command and raw in COMPOUND_CLOSERS:
            closed = _pop_group(stack, COMPOUND_CLOSERS[raw])
            command = False
        elif command and raw == "function":
            function_name = True
            command = False
        elif command and after_time and raw in ("-p", "--"):
            # `time -p { ...; }`: the option is not the command, so the group
            # or the command after it still stands where a command name does.
            time_options = raw == "-p"
        elif command and (raw in GROUP_COMMAND_WORDS or assignment(token) is not None):
            time_options = raw == "time"
            if raw == "do" and header is not None:
                header.body = index
            if raw == "coproc" and coproc_name(raws, index + 1):
                index += 1  # `coproc NAME { ...; }`: the name; the group is next
        else:
            command = False
        if closed is not None and spans is not None:
            spans.append((closed, index))
        if closed is not None and closed.function and (closed.writes or closed.reads):
            defined[closed.function] = (closed.writes, closed.reads, closed.gated)
        if closed is not None and (closed.writes or closed.reads):
            end = index + 1
            while end < len(tokens) and not is_operator(masked[end]):
                end += 1
            run = tokens[index + 1 : end]
            run_twins = masked[index + 1 : end]
            if closed.writes:
                written = writing_redirection(run)
                if written is not None:
                    return ("write", written, raw, closed.gated), defined
            if closed.reads:
                target = unsafe_reading_redirection(run, run_twins)
                if target is not None:
                    return ("read", f"<{target}", raw, closed.gated), defined
        index += 1
    return None, defined


def _pop_group(stack: list[_Group], kinds: frozenset[str]) -> _Group | None:
    """Pop the innermost open group of one of `kinds`, and every group opened
    inside it, and return it; None, leaving the stack alone, when none is open.

    A closer whose group is not the innermost is a syntax error bash runs
    nothing for; ending the nearest group it can end keeps the outer ones
    read the way bash would read the rest.
    """
    for position in range(len(stack) - 1, -1, -1):
        if stack[position].kind in kinds:
            group = stack[position]
            del stack[position:]
            return group
    return None


def runs_after_change(
    tokens: list[str],
    masked: list[str],
    raws: list[str],
    bodies: list[str],
    change: int,
    depth: int = 0,
) -> tuple[str, str] | None:
    """A gated command written before the directory change in the command that
    starts at token `change` which bash may still run after it, as (gated
    name, what it stands in), or None.

    A function's body runs when the function is called and a trap action at
    exit or on a signal, so both count wherever they stand before the change.
    Where the function is called is not worked out, which can only
    over-refuse. A loop's body, and the condition of a `while` or `until`, run
    again on the next pass, so they count when the change is in the same loop.
    The words a `for` or `select` goes through are read once, before the first
    pass, so its loop is read from its `do`, or from the `{` bash takes in
    place of it.

    Text fed to a shell or to `source` there runs where that shell starts, so
    a gated command in it counts as one written in its place: `f() { bash <<<
    'git diff -- a .env'; }; cd /tmp; f` runs git in /tmp. `bodies` are the
    here-document bodies cut from this text, for shell_fed_texts().

    A function or a trap that the text of an `eval` sets up is this shell's
    too, so that text is read as well; a loop in it has ended by the change.
    Text `source` runs from standard input is read the same way (#1142).
    `depth` counts the texts this one sits inside, and eval_scope() refuses a
    chain of them too deep to read.
    """
    fed = list(shell_fed_texts(tokens, masked, raws, bodies))
    sourced = sourced_texts(fed)
    closed: list[tuple[_Group, int]] = []
    _grouped_scan(tokens, masked, raws, {}, spans=closed)
    # Each span stops short of its closer: no command stands in front of a
    # closer in its own segment, and a segment that starts with one is no cd.
    repeated: list[tuple[range, str]] = []
    for group, end in closed:
        if group.function:
            # A redirection written after the body is opened at each call.
            stop = end + 1 + len(closer_run(masked, end))
            repeated.append(
                (range(group.start, stop), "the body of a function, which runs when it is called")
            )
        elif group.kind in COMPOUND_CLOSERS["done"] | {BRACE_LOOP}:
            span = range(group.body, end)
            if change in span:
                repeated.append((span, "a loop, which runs it again on the next pass"))
    before = (each for each in segment_positions(tokens, masked) if each[0] <= change)
    for positions in before:
        spend()
        invocation = command_words(
            [tokens[index] for index in positions],
            [masked[index] for index in positions],
            [raws[index] for index in positions],
        )
        builtin = builtin_words(invocation)
        # `function f while git ...` starts its command before the loop, so a
        # command is inside from its last word.
        when = next((what for span, what in repeated if positions[-1] in span), None)
        if trap_text(builtin) is not None:
            when = "a trap action, which runs at exit or on a signal"
        text = "".join(sourced.get(index, "") for index in positions)
        redirected = redirected_substitutions(
            [tokens[index] for index in positions], [masked[index] for index in positions]
        )
        gated = (
            gated_command(invocation, redirected) or fed_gated_name(text)
            if when is not None
            else None
        )
        if gated is not None:
            return gated, when
        scope = eval_scope(["eval", "--", text] if text else builtin, depth)
        if scope is not None:
            text_tokens, text_masked, text_raws = scope
            inner = runs_after_change(
                text_tokens, text_masked, text_raws, [], len(text_tokens), depth + 1
            )
            if inner is not None:
                return inner
    for _, last, _, _, texts in fed:
        when = next((what for span, what in repeated if last in span), None)
        gated = next(filter(None, map(fed_gated_name, texts)), None)
        if when is not None and gated is not None and last in range(change):
            return gated, when
    return None


# The input operators an `exec` that keeps the shell (no command, or a command
# that fails under `shopt -s execfail`) opens a path with for every later
# command of the shell: `<` and `<>` both open the file for reading.
EXEC_READING_OPERATORS = frozenset({"<", "<>"})

# The here-string operator. `exec <<<"$(<.env)"` makes the shell's standard
# input the text its word expands to, so a target that expands at run time
# can carry a denied file's contents to a later gated reader (#1024).
EXEC_HERE_STRING = "<<<"


def is_exec_invocation(invocation: Invocation) -> bool:
    """Is `exec` among this invocation's words?

    `exec` may stand behind `command`, `builtin` or any other wrapper word
    (`command exec <f`), and a word whose masked twin holds a live `$` or
    backtick may expand to `exec` or to nothing (`$X exec <.env`), so the
    wrapper words and the words left are read together.

    An exec with no command applies its redirections to the shell itself.
    An exec whose command cannot run does too once `shopt -s execfail` is
    set: bash then keeps the shell, and the redirections with it
    (`shopt -s execfail; exec nosuchcmd <.env; git log --stdin`, and
    `exec "" <.env`). Whether a command word follows is therefore not
    weighed: every exec is read the same way, which can only over-refuse.
    """
    words = [wrapper_word(token, raw) or "" for token, raw in invocation.wrappers]
    words += [wrapper_basename(word) for word in invocation.words]
    return "exec" in words


def expands_at_run_time(twin: str) -> bool:
    """Does a redirection target's masked twin hold a live `$` or backtick?

    The twin keeps those characters only where bash acts on them, so a target
    like `$X`, `$(printf .env)` or `` `printf .env` `` names a file the scan
    cannot read from the text. The direct form (`git log --stdin <$X`) is
    refused by the substitution check on the gated segment; an exec segment
    holds no gated word, so the target is refused here.
    """
    return "$" in twin or "`" in twin


def text_scope(text: str) -> tuple[list[str], list[str], list[str]] | None:
    """The (tokens, masked, raws) of a command text another command runs, read
    the way typed_refusal() reads a command, or None when the text does not
    split into words or its masked copy splits into a different number of
    them (typed_refusal() refuses those on its own)."""
    try:
        text = join_continuations(strip_comments(text))
        tokens = tokenize(text)
        masked = tokenize(mask_quotes_stripped(text))
        raws = raw_words(text)
    except ValueError:
        return None
    if len(tokens) != len(masked):
        return None
    return tokens, masked, raws if len(raws) == len(tokens) else tokens


def trap_text(words: list[str]) -> str | None:
    """The action a `trap` builtin runs, or None when `words` is not a trap.

    `trap [-lp] [--] ACTION SIGNAL...`: the first word after the options. A
    lone signal operand (`trap - INT`, `trap -p INT`) is read as an action too,
    which can only over-refuse.
    """
    if not words or bare(words[0]) != "trap":
        return None
    index = 1
    while index < len(words) and bare(words[index]).startswith("-") and bare(words[index]) != "-":
        index += 1
        if bare(words[index - 1]) == "--":
            break
    return words[index] if index < len(words) else None


# The signals whose `trap` action runs in the middle of the line: before every
# simple command, after one that fails, when a function or a sourced file
# returns, and after a child process ends, which any program run from the line
# is. bash reads the names in either case. It takes a real signal with or
# without SIG and by its number too; the other three have only the one name.
MIDLINE_SIGNALS = frozenset(
    {"DEBUG", "ERR", "RETURN", "CHLD", "SIGCHLD", str(int(signal.SIGCHLD))}
)


def midline_trap(words: list[str]) -> bool:
    """Is `words` a `trap` whose action may run between the commands after it?

    `trap 'cd /tmp' DEBUG; git diff -- a .env` runs git in /tmp (#1154), and so
    does `trap 'cd /tmp' CHLD; /bin/true; git diff -- a .env` (#1156). An action
    for any other signal runs at exit or when the signal arrives, so a cd in it
    is not held against the commands after the trap.
    """
    return trap_text(words) is not None and any(
        bare(word).upper() in MIDLINE_SIGNALS for word in words[2:]
    )


def shell_string_texts(invocation: Invocation) -> Iterator[str]:
    """The command strings an invocation hands to a child shell or program
    that name a gated command (`bash -c 'git log --stdin'`, `script -qc
    '...'`, `env -S '...'`), as gated_command_strings() reads them.

    A program that only prints or matches its arguments hands them to
    nothing (`echo 'git log --stdin'`), as in unlisted_program_command().
    """
    words = invocation.words
    if not words:
        return
    program = wrapper_basename(invocation.name)
    if plain_wrapper_spelling(invocation.raws[0], program) and (
        program in ARGUMENT_ONLY_PROGRAMS
        or (program in SEARCHER_PROGRAM_OPTIONS and not searcher_starts_a_program(program, words))
    ):
        return
    for index in range(1, len(words)):
        spend()
        yield from gated_command_strings(words[index])


Scope = tuple[list[str], list[str], list[str]]


def inherited_scopes(
    tokens: list[str], masked: list[str], raws: list[str]
) -> tuple[list[Scope], list[Scope]]:
    """The command texts a string runs that share this shell's descriptors,
    as (scopes the shell runs itself, scopes any command in the string may
    run), the string itself first in both.

    - The text of an `eval` and the action of a `trap` run in this shell: a
      DEBUG trap runs before every simple command and a RETURN trap when a
      function or sourced file returns, so `trap 'exec <.env' DEBUG; git log
      --stdin` opens the file for the git that follows, and an exec there
      opens its file for the shell as a typed one does. Nested ones are read
      too, down to EVAL_DEPTH_LIMIT.
    - A command string a child shell or program is handed (`bash -c 'git log
      --stdin'`, `script -qc`, `env -S`) runs in a child that inherits this
      shell's descriptors, so a gated reader there reads the file an earlier
      exec opened, but an exec there ends with the child. It is a scope for
      the reader search only.
    """
    root = (tokens, masked, raws)
    shell_scopes = [root]
    reader_scopes = [root]
    seen: set[tuple[str, bool]] = set()
    queue: list[tuple[Scope, bool, int]] = [(root, True, 0)]
    while queue:
        (scope_tokens, scope_masked, scope_raws), here, depth = queue.pop()
        found: list[tuple[str, Scope, bool]] = []
        for positions in segment_positions(scope_tokens, scope_masked):
            spend()
            invocation = command_words(
                [scope_tokens[index] for index in positions],
                [scope_masked[index] for index in positions],
                [scope_raws[index] for index in positions],
            )
            words = builtin_words(invocation)
            # The text came out of a command raw_words() has already read, so
            # it holds no stand-in character and raw_words() reads it too.
            for text, inner_tokens, inner_masked, _ in evaluated_commands(words):
                if len(inner_tokens) == len(inner_masked):
                    inner_raws = raw_words(text)
                    found.append(
                        (
                            text,
                            (
                                inner_tokens,
                                inner_masked,
                                inner_raws if len(inner_raws) == len(inner_tokens) else inner_tokens,
                            ),
                            here,
                        )
                    )
            action = trap_text(words)
            if action is not None and (inner := text_scope(action)) is not None:
                found.append((action, inner, here))
            for string in shell_string_texts(invocation):
                if (inner := text_scope(string)) is not None:
                    found.append((string, inner, False))
        for text, inner, runs_here in found:
            if (text, runs_here) in seen:
                continue
            seen.add((text, runs_here))
            if depth + 1 >= EVAL_DEPTH_LIMIT:
                raise OverBudget(
                    f"the command nests eval, trap or shell strings more than "
                    f"{EVAL_DEPTH_LIMIT} deep, further than this scan reads, so it is "
                    "refused rather than left half-read; write the command it runs directly"
                )
            if runs_here:
                shell_scopes.append(inner)
            reader_scopes.append(inner)
            queue.append((inner, runs_here, depth + 1))
    return shell_scopes, reader_scopes


def exec_reading_redirection(
    tokens: list[str], masked: list[str], raws: list[str]
) -> tuple[str, str] | None:
    """An input redirection on an `exec` that could hand a denied file to a
    gated reader in the same string, or None.

    `exec <.env` opens the file as the shell's own standard input, and
    `exec 3<.env` as descriptor 3, so every later command inherits it:
    `exec <.env; git log --stdin` and `exec 3<.env; git log --stdin <&3`
    print the first line of the file exactly as `git log --stdin <.env`
    does, with the redirection in a command of its own with no git in it
    (#1024). So when the string also holds a command group_charges() holds
    to the input rule, each `<` or `<>` target of any exec, whatever
    its descriptor, is read with unsafe_reading_target(), and a `<` or `<>`
    target that is a process substitution (`exec 3< <(cat .env)`) or a `<<<`
    here-string target that expands at run time (`exec <<<"$(<.env)"`) is
    refused outright. Where the exec
    stands relative to the gated command is not weighed: that can only
    over-refuse. Neither is whether the exec names a command: one that fails
    to run keeps the shell, and its redirections, under `shopt -s execfail`.
    An exec in the text of an `eval` or in the action of a `trap` is read
    too (both run in this shell), and a gated reader in any of those texts or
    in a command string handed to a child shell or program (`bash -c`,
    `script -qc`, `env -S`), which inherits the descriptors; see
    inherited_scopes().

    Returned as (redirection, gated name).
    """
    shell_scopes, reader_scopes = inherited_scopes(tokens, masked, raws)
    gated = next(
        (
            name
            for scope in reader_scopes
            for _, reads, name in group_charges(*scope)
            if reads
        ),
        None,
    )
    if gated is None:
        return None
    for scope_tokens, scope_masked, scope_raws in shell_scopes:
        for positions in segment_positions(scope_tokens, scope_masked):
            spend()
            segment = [scope_tokens[index] for index in positions]
            twins = [scope_masked[index] for index in positions]
            invocation = command_words(segment, twins, [scope_raws[index] for index in positions])
            if not is_exec_invocation(invocation):
                continue
            for index, twin in enumerate(twins[:-1]):
                target_twin = twins[index + 1]
                if (
                    twin in EXEC_READING_OPERATORS
                    and (
                        unsafe_reading_target(segment[index + 1], target_twin)
                        or expands_at_run_time(target_twin)
                        # `exec 3< <(cat .env)`: the substitution's output
                        # is the descriptor's content, whatever it runs.
                        or target_twin in PROCESS_SUBSTITUTION
                    )
                ) or (twin == EXEC_HERE_STRING and expands_at_run_time(target_twin)):
                    descriptor = (
                        segment[index - 1] if index and DESCRIPTOR.match(segment[index - 1]) else ""
                    )
                    return (f"{descriptor}{segment[index]}{segment[index + 1]}", gated)
    return None


# The shells that read their program from standard input when no argument
# names one. Text piped into one of these, or written as its here-string or
# here-document, is a command line, not data (#1128).
STDIN_SHELLS = frozenset({"sh", "bash", "dash", "ash", "ksh", "zsh"})
# bash's long options that take the next word as their value.
SHELL_VALUED_LONG = frozenset({"--rcfile", "--init-file"})
# A script operand that is standard input under another name.
STDIN_FILES = frozenset({"/dev/stdin", "/dev/fd/0", "/proc/self/fd/0"})
# The builtins that run the file they are given in this shell (#1140).
SOURCING_BUILTINS = frozenset({"source", "."})
PIPES = frozenset({"|", "|&"})
# One conversion of a printf format, `%%` included.
PRINTF_DIRECTIVE = re.compile(r"%(?:%|[-+ #0]*(?:\*|[0-9]+)?(?:\.(?:\*|[0-9]*))?[A-Za-z])")

# How many shell_fed_refusal() readings are open inside one another.
_fed_depth = 0


def shell_reads_stdin(words: list[str], start: int) -> bool:
    """Does the shell named at `words[start]` take its program from standard
    input?

    It does with no operand, with `-s`, and when the script it is given is
    standard input itself. A `-c` string or a script file is its program
    otherwise, and standard input is that program's data.
    """
    index = start + 1
    while index < len(words):
        word = words[index]
        if word in ("-", "--"):
            index += 1
            break
        if word.startswith("--"):
            index += 2 if word in SHELL_VALUED_LONG else 1
        elif len(word) > 1 and word[0] in "-+":
            if word[0] == "-" and "c" in word:
                return False
            if word[0] == "-" and "s" in word:
                return True
            # `-o pipefail`, `-euo pipefail`, `+O extglob`: a value each.
            index += 1 + word.count("o") + word.count("O")
        else:
            break
    return index >= len(words) or words[index] in STDIN_FILES


def stdin_shell(invocation: Invocation) -> tuple[str, bool] | None:
    """The shell this invocation starts that reads its program from standard
    input, and whether a program in front of it may start it in another
    directory or environment; or None.

    The shell may be the command itself or stand behind any program that runs
    its arguments (`timeout 5 bash`, `setarch x86_64 sh`), so each word is
    tried. A program that only prints or matches its words, a gated command
    (`shellcheck -s bash -`) and gh start no shell.

    `source /dev/stdin` and `. /dev/stdin` start none either, but run the same
    text in this one, so they are returned as the shell that reads it.
    """
    words = invocation.words
    if not words:
        return None
    builtin = builtin_words(invocation)
    operands = builtin[2:] if builtin[1:2] == ["--"] else builtin[1:]
    if STDIN_FILES.intersection(operands[:1]) and builtin[0] in SOURCING_BUILTINS:
        return builtin[0], False
    program = words[0]
    if not invocation.wrapped and (
        program in ARGUMENT_ONLY_PROGRAMS
        or program in SEARCHER_PROGRAM_OPTIONS
        or program == "gh"
        or gated_name(words, 0) is not None
    ):
        return None
    for index, word in enumerate(words):
        spend()
        shell = wrapper_basename(word)
        if shell in STDIN_SHELLS and shell_reads_stdin(words, index):
            ahead = [invocation.name, *words[1:]][:index]
            moved = any(wrapper_basename(each) in OPAQUE_WRAPPERS for each in ahead) or (
                invocation.wrapped and any(wrapper_relocates(each) for each in ahead)
            )
            return shell, moved
    return None


def decode_escapes(text: str) -> str:
    """The text with the one-letter backslash escapes printf and `echo -e`
    decode replaced; any other backslash is kept."""
    return re.sub(
        r"\\(.)", lambda match: ANSI_C_ESCAPES.get(match[1], match[0]), text, flags=re.DOTALL
    )


def printf_output(template: str, values: list[str]) -> str:
    """What `printf template values...` prints, closely enough to read the
    commands in it: each conversion prints its value as written, and the
    format is used again while values are left, as printf does."""
    template = decode_escapes(template)
    used = 0

    def convert(match: re.Match[str]) -> str:
        nonlocal used
        directive = match[0]
        if directive == "%%":
            return "%"
        used += directive.count("*")
        value = values[used] if used < len(values) else ""
        used += 1
        return decode_escapes(value) if directive.endswith("b") else value

    printed: list[str] = []
    while True:
        spend()
        before = used
        printed.append(PRINTF_DIRECTIVE.sub(convert, template))
        if used == before or used >= len(values):
            return "".join(printed)


def printed_text(invocation: Invocation) -> str | None:
    """The text an `echo` or `printf` prints, or None for any other command."""
    words = invocation.words
    if words[:1] == ["echo"]:
        start = 1
        escapes = False
        while start < len(words) and re.fullmatch(r"-[neE]+", words[start]):
            escapes = escapes or "e" in words[start]
            start += 1
        text = " ".join(words[start:])
        return decode_escapes(text) if escapes else text
    if words[:1] == ["printf"]:
        start = 2 if words[1:2] == ["--"] else 1
        # `printf -v NAME` stores its text and prints nothing.
        if start < len(words) and words[start] != "-v":
            return printf_output(words[start], words[start + 1 :])
    return None


def closer_run(masked: list[str], end: int) -> range:
    """The tokens after the closer at `end` up to the next operator, where
    the redirections of the compound command it ends stand."""
    stop = end + 1
    while stop < len(masked) and not is_operator(masked[stop]):
        stop += 1
    return range(end + 1, stop)


def compound_fed_texts(
    tokens: list[str], masked: list[str], raws: list[str], documents: dict[int, str]
) -> list[tuple[range, list[str]]]:
    """Each compound command with a here-string or cut here-document written
    after its closer, as (its tokens, those texts).

    bash gives such a redirection to every command inside, so `{ bash; } <<<
    'git diff -- a .env'` runs the text as `bash <<< ...` does.
    """
    if not any("<<" in twin for twin in masked):
        return []
    closed: list[tuple[_Group, int]] = []
    _grouped_scan(tokens, masked, raws, {}, spans=closed)
    found: list[tuple[range, list[str]]] = []
    for group, end in closed:
        run = closer_run(masked, end)
        texts = [documents[each] for each in run if each in documents]
        texts += [tokens[each + 1] for each in run[:-1] if masked[each].endswith(EXEC_HERE_STRING)]
        if texts:
            found.append((range(group.start, end), texts))
    return found


class _Pipe:
    """One open group, `(...)`, `{ ...; }` or a substitution, for
    shell_fed_texts(); the whole command is the outermost.

    `inherited` is the text on the group's own standard input, `fed` the text
    written so far into the pipeline being read, `first` the token that
    pipeline starts at, `printed` all the text the group's commands print and
    `start` its first command.
    """

    __slots__ = ("inherited", "fed", "first", "printed", "start")

    def __init__(self, inherited: list[str]) -> None:
        self.inherited = inherited
        self.fed = list(inherited)
        self.first: int | None = None
        self.printed: list[str] = []
        self.start: int | None = None


def shell_fed_texts(
    tokens: list[str], masked: list[str], raws: list[str], bodies: list[str]
) -> Iterator[tuple[int, int, str, bool, list[str]]]:
    """Each shell that reads its program from standard input, with the text
    the command line hands it there, as (first token of its pipeline, last
    token of its own command, shell, moved, texts); see stdin_shell() for
    `moved`.

    The text is what an `echo` or `printf` earlier in the pipeline prints, and
    each here-string and cut here-document on the shell or on an earlier
    command of the pipeline (`cat <<'EOF' | bash`), and each one written
    after a compound command the shell stands in (compound_fed_texts()). `bodies` are the bodies
    cut_quoted_heredocs() cut: it stops at the first line it does not read as
    plain, so they belong to the first here-document operators, in order. A
    body it did not cut is still among the tokens and is read as commands of
    this string already.
    """
    operators = (
        index
        for index, twin in enumerate(masked)
        if twin.endswith("<<") and not twin.endswith(EXEC_HERE_STRING)
    )
    documents = dict(zip(operators, bodies))
    compounds = compound_fed_texts(tokens, masked, raws, documents)
    stack = [_Pipe([])]
    stage: list[int] = []
    piped = False
    for index in range(len(tokens) + 1):
        # A separator past the end closes the last command.
        twin = masked[index] if index < len(tokens) else ";"
        if twin not in PROCESS_SUBSTITUTION and not is_operator(twin):
            stage.append(index)
            continue
        spend()
        pipe = stack[-1]
        if not stage and piped and twin == "\n":
            continue  # bash reads on past a newline after `|`
        if stage:
            if pipe.first is None:
                pipe.first = stage[0]
            if pipe.start is None:
                pipe.start = stage[0]
            texts = [documents[each] for each in stage if each in documents]
            texts += [
                tokens[each + 1]
                for each in stage[:-1]
                if masked[each].endswith(EXEC_HERE_STRING)
            ]
            invocation = command_words(
                [tokens[each] for each in stage],
                [masked[each] for each in stage],
                [raws[each] for each in stage],
            )
            shell = stdin_shell(invocation)
            if shell is not None:
                around = [
                    text for span, each in compounds if stage[-1] in span for text in each
                ]
                yield pipe.first, stage[-1], *shell, [*pipe.fed, *around, *texts]
            printed = printed_text(invocation)
            if printed is not None:
                texts.append(printed)
            pipe.fed += texts
            pipe.printed += texts
            stage = []
        piped = twin in PIPES
        if twin in ("(", "{") or twin in PROCESS_SUBSTITUTION:
            stack.append(_Pipe(pipe.fed))
        elif twin in (")", "}"):
            if len(stack) > 1:
                stack.pop()
                outer = stack[-1]
                outer.fed += pipe.printed
                outer.printed += pipe.printed
                outer.first = pipe.start if outer.first is None else outer.first
                outer.start = pipe.start if outer.start is None else outer.start
        elif not piped:
            pipe.fed = list(pipe.inherited)
            pipe.first = None


def sourced_texts(fed: Iterable[tuple[int, int, str, bool, list[str]]]) -> dict[int, str]:
    """The text each `source` or `.` in shell_fed_texts() runs in this shell,
    by the last token of its command.

    What that text defines, traps or changes directory to outlives it, as
    with an eval, so its callers read it as the text of one (#1142).
    """
    return {
        last: "\n".join(texts) for _, last, shell, _, texts in fed if shell in SOURCING_BUILTINS
    }


def fed_gated_name(text: str) -> str | None:
    """The gated command that text fed to a shell names, as written or once
    the shell has read its quotes, or None."""
    gated = string_gated_name(text) or string_gated_name(unquoted(text))
    if gated is None and spells_a_gated_name(text):
        return "a gated command"
    return gated


def shell_fed_refusal(
    fed: Iterable[tuple[int, int, str, bool, list[str]]],
    cdpath: bool,
    entered: dict[int, tuple[bool, str | None]],
) -> str | None:
    """Why text this command feeds to a shell as its program is refused, or
    None (#1128).

    `echo 'git diff --no-index /dev/null .env' | bash` prints the `.env` as
    surely as the command typed on its own, and so do the same text from
    `printf`, in a here-string and in a here-document, while the words of
    this string hold only an echo and a bash. So each text that names a gated
    command is read as a command of its own, and all of them together when
    there are several, since the shell reads one after another. A text
    that names none is left alone, as gated_command_strings() leaves one,
    unless `source` runs it: what it assigns then stays set in this shell.

    `entered` gives, for the token a pipeline starts at, typed_refusal()'s
    `changed` and `left` from before it. The shell starts in the directory
    this one is in, so a gated command in the text is refused after a cd that
    left the checkout, and behind a wrapper that may start the shell
    elsewhere, whatever its arguments are.
    """
    global _fed_depth
    for first, _, shell, moved, texts in fed:
        changed, left = entered.get(first, (True, None))
        for text in [*texts, "\n".join(texts)] if len(texts) > 1 else texts:
            spend()
            gated = fed_gated_name(text)
            if gated is None and shell not in SOURCING_BUILTINS:
                continue
            if gated is not None and (moved or left is not None):
                return (
                    f"{shell} runs `{gated}` from text on its standard "
                    f"input, and {f'`{left}`' if left is not None else 'the program in front of it'} "
                    "may start it outside this checkout, where the operand checks here do "
                    "not hold; run the command on its own from the checkout instead"
                )
            if _fed_depth >= EVAL_DEPTH_LIMIT:
                raise OverBudget(
                    f"the command feeds a shell text that feeds another shell more than "
                    f"{EVAL_DEPTH_LIMIT} deep, further than this scan reads, so it is "
                    "refused rather than left half-read; write the command it runs directly"
                )
            _fed_depth += 1
            try:
                reason = refusal(text, cdpath=cdpath, changed=changed)
            finally:
                _fed_depth -= 1
            if reason is not None:
                return (
                    f"{shell} runs the text on its standard input as commands, and that "
                    f"text is refused here on its own: {reason}. A command printed into "
                    "a shell by echo or printf, or handed to it as a here-string or a "
                    "here-document, runs as though it were typed, so it is read that way"
                )
    return None


def global_refusal(arguments: list[str]) -> str | None:
    """The refused option, if one appears before the subcommand.

    Only the options ahead of the subcommand are read here: `-c` and `-C`
    after it are diff options with no such reach. A global option that takes
    its value as the next word (GLOBAL_VALUE_NEXT) steps over that word, so
    `git --attr-source HEAD --git-dir=evil log` reads on past `HEAD`.
    """
    index = 0
    while index < len(arguments):
        token = arguments[index]
        if not token.startswith("-"):
            return None
        if token.split("=", 1)[0] in REFUSED_GLOBAL:
            return token
        index += 2 if token in GLOBAL_VALUE_NEXT else 1
    return None


def git_subcommand(arguments: list[str]) -> str:
    """The subcommand word of git's `arguments`, or "" when there is none.

    The first word that is not a global option or the separate value of one
    (GLOBAL_VALUE_NEXT): in `git --attr-source HEAD difftool` it is
    `difftool`, not `HEAD`.
    """
    index = 0
    while index < len(arguments):
        token = arguments[index]
        if not token.startswith("-"):
            return token
        index += 2 if token in GLOBAL_VALUE_NEXT else 1
    return ""


# The first word of each gated command: what a command name has to become in
# the shell for the command to be one this hook reads. See spelled_names().
GATED_NAMES = frozenset({"git", *(prefix[0] for prefix in GATED_PREFIXES)})

# The escapes bash decodes inside `$'...'` to a single character, and for
# `\xHH`, `\uHHHH` and `\UHHHHHHHH` the most hex digits each one reads.
ANSI_C_ESCAPES = {
    "a": "\a", "b": "\b", "e": "\x1b", "E": "\x1b", "f": "\f", "n": "\n",
    "r": "\r", "t": "\t", "v": "\v", "\\": "\\", "'": "'", '"': '"', "?": "?",
}
ANSI_C_HEX = {"x": 2, "u": 4, "U": 8}

# The most words one brace-expanded name is read as; a word that expands to
# more is read as every gated name at once (see spelled_names()).
MAX_SPELLED_WORDS = 32


def ansi_c_body(text: str, start: int) -> tuple[str, int]:
    """The `$'...'` body that begins at `start`, decoded, and the index past
    its closing quote. `\\'` does not end the string, as it does not in bash;
    a backslash before anything bash does not decode is kept."""
    out: list[str] = []
    index = start
    while index < len(text) and text[index] != "'":
        if text[index] != "\\" or index + 1 == len(text):
            out.append(text[index])
            index += 1
            continue
        escape = text[index + 1]
        hex_digits = (
            re.match(rf"[0-9a-fA-F]{{1,{ANSI_C_HEX[escape]}}}", text[index + 2 :])
            if escape in ANSI_C_HEX
            else None
        )
        octal_digits = re.match(r"[0-7]{1,3}", text[index + 1 :])
        if escape in ANSI_C_ESCAPES:
            out.append(ANSI_C_ESCAPES[escape])
            index += 2
        elif hex_digits:
            out.append(chr(int(hex_digits.group(), 16)))
            index += 2 + len(hex_digits.group())
        elif octal_digits:
            out.append(chr(int(octal_digits.group(), 8) & 0xFF))
            index += 1 + len(octal_digits.group())
        else:
            out.append("\\")
            index += 1
    return "".join(out), index + 1


def shell_word(raw: str) -> list[tuple[str, bool]] | None:
    """A word as typed, read the way bash reads it before expansion: each
    character with whether it was quoted. Quote marks and escaping
    backslashes are removed, `$'...'` is decoded and `$"..."` is read as
    `"..."`. None when the word carries a `$` or a backtick that bash would
    expand at run time, which this scan cannot read and expands_at_runtime()
    answers for."""
    chars: list[tuple[str, bool]] = []
    index = 0
    while index < len(raw):
        char = raw[index]
        if raw.startswith("$'", index):
            body, index = ansi_c_body(raw, index + 2)
            chars.extend((piece, True) for piece in body)
        elif raw.startswith('$"', index):
            index += 1
        elif char == "'":
            close = raw.find("'", index + 1)
            close = len(raw) if close < 0 else close
            chars.extend((piece, True) for piece in raw[index + 1 : close])
            index = close + 1
        elif char == '"':
            index += 1
            while index < len(raw) and raw[index] != '"':
                if raw[index] in EXPANSION:
                    return None
                if raw[index] == "\\" and raw[index + 1 : index + 2] in ('"', "\\", "$", "`"):
                    index += 1
                chars.append((raw[index : index + 1], True))
                index += 1
            index += 1
        elif char == "\\":
            chars.append((raw[index + 1 : index + 2], True))
            index += 2
        elif char in EXPANSION:
            return None
        else:
            chars.append((char, False))
            index += 1
    return chars


def brace_expansions(chars: list[tuple[str, bool]]) -> list[list[tuple[str, bool]]]:
    """The words bash expands a word's unquoted comma brace groups into,
    innermost group first, dropping the empty ones bash drops. A `{..}`
    range is not modelled; brace_would_expand() refuses it as a name."""
    opening = None
    for index, (char, quoted) in enumerate(chars):
        if quoted:
            continue
        if char == "{":
            opening = index
        elif char == "}" and opening is not None:
            body = chars[opening + 1 : index]
            commas = [cut for cut, (piece, flag) in enumerate(body) if piece == "," and not flag]
            if not commas:
                opening = None
                continue
            cuts = [-1, *commas, len(body)]
            expanded: list[list[tuple[str, bool]]] = []
            for left, right in itertools.pairwise(cuts):
                spend()
                word = chars[:opening] + body[left + 1 : right] + chars[index + 1 :]
                expanded.extend(brace_expansions(word))
                if len(expanded) > MAX_SPELLED_WORDS:
                    return expanded
            return expanded
    return [chars] if chars else []


def spelled_names(raw: str) -> frozenset[str]:
    """The gated names bash may run a word typed as `raw` as, when it does
    not spell one out plainly.

    The gate reads a command name as shlex hands it back, which is not what
    bash runs: a brace group (`{git,}`) expands, an unquoted wildcard in the
    name (`/usr/bin/g?t`, or `g?t` beside a file named `git`) matches a
    file, and ANSI-C or locale quoting (`$'git'`, `$'\\x67it'`, `$"git"`)
    is decoded. Each reading is cut to its last path component and compared
    with GATED_NAMES; a wildcard is matched against them as the pattern it
    is, so a bare `*` names every one. A word that expands to more than
    MAX_SPELLED_WORDS words is read as every gated name, which can only
    over-refuse. A word whose shlex reading already ends in the name is left
    to the rest of the scan, which reads it as typed.
    """
    if not any(char in raw for char in "{*?[$\\'\""):
        return frozenset()
    chars = shell_word(raw)
    if chars is None:
        return frozenset()
    expanded = brace_expansions(chars)
    if len(expanded) > MAX_SPELLED_WORDS:
        return GATED_NAMES
    names: set[str] = set()
    for word in expanded:
        cut = max((index for index, (char, _) in enumerate(word) if char == "/"), default=-1)
        last = word[cut + 1 :]
        if any(char in GLOB and not quoted for char, quoted in last):
            pattern = "".join(char if not quoted else glob.escape(char) for char, quoted in last)
            names.update(name for name in GATED_NAMES if fnmatch.fnmatchcase(name, pattern))
        else:
            names.update({"".join(char for char, _ in last)} & GATED_NAMES)
    return frozenset(names)


def ansi_c_split_mismatch(command: str) -> bool:
    """Does an unquoted `$'...'` in the command end somewhere other than
    where shlex ends it?

    bash reads `\\'` inside `$'...'` as a quote character, not the end of the
    string; shlex knows no `$'...'` and ends the string at that quote. So
    `echo $'\\'' ; git diff ...` is one echo to bash and two commands to
    shlex, and every word after the quote is split differently than bash
    splits it. Such a command is refused rather than read misaligned.
    """
    quote = ""
    index = 0
    while index < len(command):
        char = command[index]
        if quote == "'":
            if char == "'":
                quote = ""
        elif quote == '"':
            if char == "\\":
                index += 1
            elif char == '"':
                quote = ""
        elif char == "\\":
            index += 1
        elif command.startswith("$'", index):
            _, past = ansi_c_body(command, index + 2)
            close = command.find("'", index + 2)
            if close < 0 or past != close + 1:
                return True
            index = past
            continue
        elif char in "'\"":
            quote = char
        index += 1
    return False


def decoded_word(raw: str) -> str | None:
    """A word that carries `$'...'` or `$"..."` quoting, written as the
    single-quoted literal bash reads it as, or None when it carries neither
    or expands at run time (see shell_word())."""
    if "$'" not in raw and '$"' not in raw:
        return None
    chars = shell_word(raw)
    if chars is None:
        return None
    return shlex.quote("".join(char for char, _ in chars))


def spelled_name_refusal(
    tokens: list[str], raws: list[str], cdpath: bool, changed: bool = False
) -> str | None:
    """Why the command is refused once its words are read the way bash
    expands or decodes them, or None.

    shlex keeps the `$` of `$'...'` and `$"..."` and decodes no escape, so
    `git show $'--output=cosign.pub' HEAD` reached the scan as
    `$--output=cosign.pub`, and `sh -c $'\\x67it diff ...'` handed it a
    string naming no gated command. Each such word is read again as the
    literal bash decodes it to. Then, for each gated name a word may become
    (spelled_names()), the command is read again with every such word
    written as that name, and refused when that reading is (`/usr/bin/g?t
    diff --no-index a b` is read as `git diff --no-index a b`). A reading
    that leaves the command alone leaves it alone here too (`/usr/bin/g?t
    status`, `ls /usr/bin/g*`), so the extra readings can only add
    refusals. They are not repeated inside themselves, so a command reads
    at most len(GATED_NAMES) + 1 times more.
    """
    decoded = list(raws)
    spelled: list[tuple[int, frozenset[str]]] = []
    for index, (token, raw) in enumerate(zip(tokens, raws, strict=True)):
        spend()
        literal = decoded_word(raw)
        if literal is not None:
            decoded[index] = literal
        names = spelled_names(raw)
        if names and token.rsplit("/", 1)[-1] not in names:
            spelled.append((index, names))
    readings: list[tuple[str, list[str]]] = []
    if decoded != raws:
        readings.append(("", decoded))
    for name in sorted(set().union(*(names for _, names in spelled))):
        rewritten = list(decoded)
        for index, names in spelled:
            if name in names:
                rewritten[index] = name
        readings.append((name, rewritten))
    for name, rewritten in readings:
        reason = refusal(" ".join(rewritten), spell_names=False, cdpath=cdpath, changed=changed)
        if reason is None:
            continue
        if not name:
            written = next(raw for raw, word in zip(raws, decoded, strict=True) if raw != word)
            return (
                f"{written} is quoting bash decodes before the command runs, and the "
                f"command is refused once the word is written as bash reads it: {reason}"
            )
        written = next(raws[index] for index, names in spelled if name in names)
        return (
            f"{written} is a name bash may run as {name} once it expands or "
            "decodes the word, and the command is refused when it is written "
            f"that way: {reason}"
        )
    return None


# The characters that open an extglob group when an unquoted `(` touches
# them. See extglob_flattened().
EXTGLOB_OPENERS = frozenset("@?*+!")


def extglob_flattened(command: str) -> tuple[str, str] | None:
    """The command with each unquoted extglob group written as `*`, and the
    first group as typed, or None when it has none.

    With `shopt -s extglob` on, `@(...)`, `?(...)`, `*(...)`, `+(...)` and
    `!(...)` are part of the word they touch and match files the way `*`
    does, and Claude Code runs a call one line at a time, so a first line
    `shopt -s extglob` turns them on for the next. The tokenizer ends a
    segment at the `(`, so `/usr/bin/g@(i)t diff /dev/null ./.env` reached
    the scan as `/usr/bin/g@`, a subshell and a command named `t`, and none
    of them is git. Read as `/usr/bin/g*t`, it is the wildcard name
    spelled_names() already reads as git. A group can only match what `*`
    matches, so the reading can only over-refuse: `ls @(README|AGENTS).md`
    reads as `ls *.md` and still passes. A group runs to its matching `)`
    in the quote-masked command, so a quoted `'@'(x)` or `@'('` is no
    group, and an opener with no matching `)` is left as typed. The `*` a
    group is written as opens the next one when a `(` touches it
    (`g@(i)(t)` is `g*`), as bash reads `*(t)`.
    """
    masked = mask_quotes(command)
    closing: dict[int, int] = {}
    opened: list[int] = []
    for index, char in enumerate(masked):
        spend()
        if char == "(":
            opened.append(index)
        elif char == ")" and opened:
            closing[opened.pop()] = index
    out: list[str] = []
    unquoted_opener = False
    first = None
    index = 0
    while index < len(command):
        spend()
        if masked[index] == "(" and unquoted_opener and index in closing:
            close = closing[index]
            first = first or command[index - 1 : close + 1]
            out[-1] = "*"
            index = close + 1
            continue
        out.append(command[index])
        unquoted_opener = masked[index] in EXTGLOB_OPENERS
        index += 1
    if first is None:
        return None
    return "".join(out), first


def refusal(
    command: str, spell_names: bool = True, cdpath: bool = False, changed: bool = False
) -> str | None:
    """Why this command is blocked, or None when it is left alone.

    The command is read as typed first (typed_refusal()). With
    `spell_names`, a command that passes is read again the way bash expands
    and decodes its words (spelled_name_refusal()), and then with each
    extglob group written as `*` (extglob_flattened()), so those readings
    only ever add a refusal and never change the reason one already gets.

    `changed` is set when the command is a substitution read on its own and
    an earlier command of the line around it has already run (see
    directory_change_leaves()): `ln -s / t; x="$(cd t && git diff -- x
    .env)"` reads the quoted value here, and without it `cd t` was judged
    from the disk as it is before the link exists (#972).
    """
    cdpath = cdpath or "CDPATH" in command or "CDPATH" in os.environ
    reason = typed_refusal(command, cdpath, changed)
    if reason is not None or not spell_names:
        return reason
    reason = spelled_refusal(command, cdpath, changed)
    if reason is not None:
        return reason
    flattened = extglob_flattened(join_continuations(command))
    if flattened is None:
        return None
    rewritten, group = flattened
    reason = refusal(rewritten, cdpath=cdpath, changed=changed)
    if reason is None:
        return None
    if len(group) > 40:
        group = group[:37] + "..."
    return (
        f"{group} is an extglob pattern: with `shopt -s extglob` on, bash reads it as "
        "part of the word it touches and matches the word against files the way * "
        "is, and the command is refused once the pattern is read as *: "
        f"{reason}"
    )


def spelled_refusal(command: str, cdpath: bool, changed: bool = False) -> str | None:
    """The reading refusal() makes the way bash expands and decodes the
    command's words (spelled_name_refusal()), or None."""
    try:
        command = join_continuations(strip_comments(drop_quoted_heredoc_bodies(command)))
        tokens = tokenize(command)
        raws = raw_words(command)
    except ValueError:
        return None
    if ansi_c_split_mismatch(command):
        return (
            "a $'...' string in the command carries an escaped quote (\\'), which "
            "bash reads as part of the string and this scan's word splitter reads "
            "as its end, so the words after it cannot be matched to the ones bash "
            "runs; write the quote as \\x27 or quote the string another way"
        )
    if len(tokens) != len(raws):
        return None
    return spelled_name_refusal(tokens, raws, cdpath, changed)


def arithmetic_refusal(name: str, reach: str) -> str:
    """The reason given for arithmetic that names a REFUSED_ENVIRONMENT name."""
    return (
        f"an arithmetic command or expansion names {name}, which {reach}. "
        f"`(( {name} = 1 ))`, `$(( {name} = 1 ))`, `$[{name}=1]`, a substring offset or length "
        f"(`${{x:{name}=1}}`), an array subscript (`a[{name}=1]=x`) and a `[[ ]]` number "
        f"comparison (`[[ x={name}=1 -eq 1 ]]`) "
        "assign it with no NAME=value word, and the new value reaches every later "
        "command the same way -- HOME, PATH and the GIT_CONFIG_* settings env are "
        "already exported -- so "
        "arithmetic naming these is refused wherever it is written; use another "
        "variable name"
    )


def default_refusal(name: str, reach: str) -> str:
    """The reason given for a `${name:=value}` that assigns a
    REFUSED_ENVIRONMENT name."""
    return (
        f"a `${{{name}:=value}}` or `${{{name}=value}}` expansion assigns {name}, which "
        f"{reach}. bash stores the value when the name has none, with no NAME=value word, "
        "and it reaches every later command once the name is exported, so the expansion "
        f"is refused wherever it is written; `${{{name}:-value}}` reads the name with a "
        "fallback and assigns nothing"
    )


def typed_refusal(command: str, cdpath: bool, changed: bool = False) -> str | None:
    """Why this command is blocked as its words are typed, or None."""
    command, bodies = cut_quoted_heredocs(command)
    body = heredoc_body_quote(command)
    if body is not None:
        return (
            f"the here-document body line {body!r} holds a quote mark or `#`, which bash "
            "reads there as plain text but this scan would read as shell, so a quote "
            "could hide the commands after the body and a `#` could hide a `$(...)` "
            "bash still runs; write the delimiter quoted on a plain line of its own "
            "(`cat <<'EOF'`), or put the text in a file"
        )
    try:
        command = join_continuations(strip_comments(command))
        tokens = tokenize(command)
        masked = tokenize(mask_quotes_stripped(command))
        raws = raw_words(command)
    except ValueError:
        # Unbalanced quoting. What the shell would do with it cannot be read
        # here, so it is refused rather than guessed at.
        return "the command cannot be parsed as shell words, so its git arguments cannot be checked"
    if len(tokens) != len(masked) or len(tokens) != len(raws):
        # The masked copy split differently, so which tokens are separators
        # cannot be told; refused rather than guessed at.
        return "the command's quoting cannot be matched to its words, so its git arguments cannot be checked"
    # Every word after a detached env -S is read as its string: a redirection
    # of any shape may stand between the two. It ends with env's own command.
    # An operator inside open backticks ends a command of the substitution, not
    # env's own, so it is not one here.
    in_backticks = False
    env_twins: list[str] = []
    for twin in masked:
        env_twins.append("Q" if in_backticks and is_operator(twin) else twin)
        in_backticks ^= twin.count("`") % 2 == 1
    split_strings: set[int] = set()
    for positions in segment_positions(tokens, env_twins):
        env_seen = split_seen = False
        for index in positions:
            if split_seen:
                split_strings.add(index)
            split_seen = split_seen or (env_seen and env_split_string_detached(bare(tokens[index])))
            env_seen = env_seen or wrapper_basename(tokens[index]) == "env"
    for index, (token, twin) in enumerate(zip(tokens, masked, strict=True)):
        # Read before the segments are walked, because the word need not be
        # in a segment that names a gated command at all: an `export` in an
        # earlier segment reaches the later shellcheck just as a leading
        # assignment does, and an `export` in a string that runs nothing
        # gated reaches the *next* Bash call, whose command this hook is not
        # reading yet.
        if runtime_assignment(token, twin):
            return (
                f"{token} carries a `$` or a backtick sitting next to an `=`, which is "
                "bash rebuilding the word before the command runs rather than the "
                "literal spelling this scan reads -- `export "
                "GIT_EXTERNAL_DIFF$'=./evil'` concatenates the bareword and the ANSI-C "
                "quote into one word and exports GIT_EXTERNAL_DIFF=./evil, and "
                "assigned_environment() would only find the name up to the `=` sitting "
                "inside the quote. A word whose assigned name this scan cannot read as "
                "typed and whose known prefix could still be one of REFUSED_ENVIRONMENT's "
                "names is refused rather than assumed clear of it; write the assignment "
                "as a literal NAME=value word instead"
            )
        split_escape = env_split_escape(token)
        if split_escape is not None:
            return (
                f"{token} is env's -S/--split-string argument and carries a backslash "
                f"escape ({split_escape!r}) -- `\\_`, `\\ `, `\\c`, `\\#`, `\\$`, a quote, "
                "or a control-character spelling -- which env's own splitting language "
                "reads before this scan's word.split() ever runs, so a word boundary (or "
                "an assignment word.split() does not see split out) can hide inside it: "
                "`\\_` separates two words the way an unescaped space does, and "
                "word.split() does not split there. Write the assignment and the command "
                "as separate words instead of inside a split string with an escape in it"
            )
        assigned = assigned_environment(token, split=index in split_strings)
        if assigned is not None:
            name, reach = assigned
            return (
                f"{name} {reach}, so the command is no longer the read or the lint the "
                "allow list describes. The assignment stands before the command name, so "
                "it is refused wherever it is written -- on the command, behind env "
                "including its -i, -S and --split-string forms, or as an export, declare "
                "or typeset in another command of the same string -- in both of bash's "
                "assignment operators, since += on an unset variable creates it, and "
                "whatever value it carries, since no pre-approved command needs it set. The "
                "Bash tool's shell outlives one call, so an export left unrefused here "
                "would be in the environment of the next call's command; pass what the "
                "command needs after its name instead"
            )
    arithmetic = arithmetic_named_environment(tokens, masked) or expansion_named_environment(
        command
    )
    if arithmetic is not None:
        return arithmetic_refusal(*arithmetic)
    descriptor = descriptor_named_environment(command)
    if descriptor is not None:
        name, reach = descriptor
        return (
            f"a `{{name}}>` redirection names {name}, which {reach}. bash opens the "
            "file and assigns the new descriptor's number to the name in braces, and "
            f"evaluates a subscript there as arithmetic -- `exec {{{name}}}>/dev/null` "
            f"and `exec {{a[{name}=7]}}>/dev/null` each set {name} with no NAME=value "
            "word -- and the "
            "new value reaches every later command, since HOME, PATH and the "
            "GIT_CONFIG_* settings env are already exported; give the descriptor "
            "another variable name"
        )
    defaulted = default_named_environment(command)
    if defaulted is not None:
        return default_refusal(*defaulted)
    backticked = backtick_refusal(command)
    if backticked is not None:
        return backticked
    # Nested scans must retain the outer shell's possible CDPATH setting.
    cdpath = cdpath or "CDPATH" in command or "CDPATH" in os.environ
    left: str | None = None
    # The directories the shell may be in, for directory_change_leaves(): the
    # root, and the directory the hook starts in when that is inside it, since
    # the session's directory carries over from an earlier call.
    root = checkout_root()
    reached = {root}
    cwd = os.path.realpath(os.getcwd())
    if cwd.startswith(root + os.sep):
        reached.add(cwd)
    # Set once a command other than a directory change or a git read has run, for
    # directory_change_leaves(): it may have made the directory a later cd
    # names, which the disk read there cannot see yet. A nested reading of a
    # substitution starts with the outer line's flag (#972).
    # Read from the whole command, so once rather than for each segment.
    exports_functions = all(allexport_and_function(command))
    # `changed` and `left` as they stand before each command, by its first
    # token, for shell_fed_refusal().
    entered: dict[int, tuple[bool, str | None]] = {}
    shell_fed = list(shell_fed_texts(tokens, masked, raws, bodies))
    sourced = sourced_texts(shell_fed)
    for positions in segment_positions(tokens, masked):
        entered[positions[0]] = (changed, left)
        segment = [tokens[index] for index in positions]
        twins = [masked[index] for index in positions]
        if segment and wrapper_basename(segment[0]) == "env":
            # A detached env -S/--split-string, in any spelling env
            # accepts (clustered, abbreviated) -- its own word, not
            # `-S'...'` or `--split-string='...'` attached to one word:
            # the string env re-splits is the word right after it, and a
            # backslash in that word is env's splitting language the same
            # as it is when the option and the string share a word --
            # env_split_escape() only reads the attached spellings, since
            # that is the one where the token itself carries the option's
            # name. Scoped to a segment whose own first word is `env`,
            # since `-S` is also git's pickaxe option (`git log -S`,
            # `git diff -S`) and belongs to whatever command reads it --
            # arming on the bare word regardless of position let
            # `git log -S 'foo\bar' --oneline`, an ordinary pickaxe search
            # with a backslash in it, refuse for a reach it never has.
            for index, word in enumerate(segment[1:], start=1):
                if env_split_string_detached(bare(word)) and index + 1 < len(segment):
                    # With a redirection in between, which later word is the
                    # string is not worked out: each of them is read.
                    rest = segment[index + 1 :]
                    if not any(REDIRECTION.match(twin) for twin in twins[index + 1 :]):
                        rest = rest[:1]
                    following = next((each for each in rest if "\\" in bare(each)), None)
                    if following is not None:
                        return (
                            f"{following} is the word right after a detached env "
                            "-S/--split-string and carries a backslash escape -- "
                            "`\\_`, `\\ `, `\\c`, `\\#`, `\\$`, a quote, or a "
                            "control-character spelling -- which env's own splitting "
                            "language reads before this scan's word.split() ever runs, "
                            "the same reach env_split_escape() already refuses when the "
                            "option and the string share one word (`-S'...'`); env reads "
                            "its argument the same way whichever word carries the "
                            "option. Write the assignment and the command as separate "
                            "words instead of inside a split string with an escape in it"
                        )
        invocation = command_words(segment, twins, [raws[index] for index in positions])
        redirected = redirected_substitutions(segment, twins)
        if left is not None or _session_outside is not None:
            gated = gated_command(invocation, redirected)
            if gated is not None and left is None:
                return (
                    f"the session's working directory, {_session_outside}, is outside "
                    f"this checkout, so `{gated}` would run there, and every operand "
                    "check here resolves paths against the checkout: from a directory "
                    "outside any repository `git diff -- notes.txt .env` falls back to "
                    "--no-index on its own and prints both files. The Bash tool keeps a "
                    "`cd` from an earlier call, so this is the same directory change as "
                    "`cd /some/dir && git diff`, made in another call. Run `cd "
                    "\"$CLAUDE_PROJECT_DIR\"` as a call of its own first, then run the "
                    "command"
                )
            if gated is not None:
                return (
                    f"`{left}` may move the shell out of this checkout before `{gated}` "
                    "runs, and every operand check here resolves paths against the "
                    "checkout: `cd /some/dir && git diff -- a.env b` passed as two "
                    "in-tree operands, then git ran outside any repository, fell back to "
                    "--no-index on its own and printed both files. It is the shell's "
                    "spelling of `git -C DIR` and `env -C DIR`, which are refused for the "
                    "same reason. A cd to the project root (`cd \"$CLAUDE_PROJECT_DIR\"`) "
                    "or into a literal relative path inside the checkout (`cd tests`) is "
                    "not refused; otherwise run the command from the checkout and name "
                    "the paths"
                )
        moved = directory_change_leaves(invocation, cdpath, reached, changed)
        if left is None and moved is not None:
            left = moved
        # A substitution in this invocation runs before its command does, so
        # it is read with the flag as the earlier commands left it.
        before = changed
        words = invocation.words[1:] if invocation.words[:1] == ["builtin"] else invocation.words
        if words and words[0] not in DIRECTORY_CHANGERS and not tree_reader(invocation):
            changed = True
        # A substitution runs a command too, also in an assignment standing
        # alone: `x="$(ln -s /tmp t)"; cd t` follows the link it made (#972).
        if any(
            carries_command_substitution(word, twin)
            for word, twin in [*invocation.assigned, *zip(invocation.words, invocation.twins)]
        ):
            changed = True
        # The commands an eval here runs are checked for what they assign or
        # unset, as this one is.
        builtin = builtin_words(invocation)
        ran = [invocation]
        # Every name the eval texts mention, for attribute_named_environment().
        named_tokens = list(tokens)
        for text, inner_tokens, inner_masked, inner in evaluated_commands(builtin):
            if len(inner_tokens) != len(inner_masked):
                return (
                    "the quoting in the text an eval runs cannot be matched to its words, "
                    "so what that text assigns or unsets cannot be checked"
                )
            later = later_text_refusal(text, inner_tokens, inner_masked)
            if later is not None:
                return later
            named_tokens.extend(inner_tokens)
            ran.extend(inner)
        # What a trap action runs, kept apart from `ran`: it runs later, so
        # a cd in it does not move the commands after the trap, unless the
        # trap is one that runs between them (midline_trap(), below).
        trap_ran: list[Invocation] = []
        for invocation_run in ran:
            trapped = trapped_commands(builtin_words(invocation_run))
            for text, inner_tokens, inner_masked, inner in trapped:
                if len(inner_tokens) != len(inner_masked):
                    return (
                        "the quoting in a trap action cannot be matched to its words, so "
                        "what that action assigns cannot be checked"
                    )
                later = later_text_refusal(text, inner_tokens, inner_masked)
                if later is not None:
                    return later
                named_tokens.extend(inner_tokens)
                trap_ran.extend(inner)
        # A cd or pushd in the text an eval runs moves this shell as a typed
        # one does, so it leaves the checkout for the commands after it too.
        # The commands in that text run one after another, so each is read with
        # the flag as the ones before it left it: `eval 'ln -s /tmp t; cd t'`
        # follows the link the same text made, as the typed form does (#945).
        # Text `source` runs from standard input moves it the same way (#1142);
        # shell_fed_refusal() checks the rest of what that text does.
        sourced_text = "".join(sourced.get(index, "") for index in positions)
        sourced_ran = [
            each
            for *_, inner in evaluated_commands(
                ["eval", "--", sourced_text] if sourced_text else []
            )
            for each in inner
        ]
        midline_ran = [
            each
            for words in map(builtin_words, [*ran, *sourced_ran])
            if midline_trap(words)
            for *_, inner in trapped_commands(words)
            for each in inner
        ]
        inner_changed = before
        for inner in [*ran[1:], *sourced_ran, *midline_ran]:
            moved = directory_change_leaves(inner, cdpath, reached, inner_changed)
            if left is None and moved is not None:
                left = moved
            inner_words = inner.words[1:] if inner.words[:1] == ["builtin"] else inner.words
            if (
                inner_words
                and inner_words[0] not in DIRECTORY_CHANGERS
                and not tree_reader(inner)
            ) or any(
                carries_command_substitution(word, twin)
                for word, twin in [*inner.assigned, *zip(inner.words, inner.twins)]
            ):
                inner_changed = True
        # The first change that leaves is held against the commands written
        # before it that bash may still run after it. A gated command after it
        # is refused above.
        rerun = (
            runs_after_change(tokens, masked, raws, bodies, positions[0])
            if left is not None and entered[positions[0]][1] is None
            else None
        )
        if rerun is not None:
            gated, when = rerun
            return (
                f"`{left}` may move the shell out of this checkout, and `{gated}`, "
                f"written before it, stands in {when}, so it may run after the move, "
                "where the operand checks here do not hold: `f() { git diff -- a.env b; "
                "}; cd /some/dir; f` prints both files exactly as `cd /some/dir && git "
                "diff -- a.env b` does. Whether it does run again is not worked out; run "
                "the command from the checkout, in a call of its own without the "
                "directory change"
            )
        removed = next(filter(None, map(removed_settings_environment, [*ran, *trap_ran])), None)
        if removed is not None:
            return (
                f"`{removed}` takes git's settings environment ({SETTINGS_ENVIRONMENT}) "
                "out of the command's environment. `.claude/settings.json` sets "
                "safe.bareRepository=explicit through those variables so git refuses a "
                "bare repository a branch commits; without them git falls back to "
                "safe.bareRepository=all and `git log -p` runs a diff textconv program "
                "the planted folder's config names. Removing them is refused wherever "
                "it is written -- unset, export -n, declare or typeset +x, env -u, and "
                "env -i or exec -c, which empty the whole environment, in the text an "
                "eval runs too -- since the Bash tool's shell outlives one call; run the "
                "command without clearing them"
            )
        builtins = [builtin_words(each) for each in [*ran, *trap_ran]]
        exporter = next(filter(None, map(exported_function, builtins)), None)
        if exporter is not None:
            return (
                f"`{exporter}` exports a shell function, and every bash script started "
                "after it takes the function in place of the command of that name, so a "
                "pre-approved script runs code it never names, as with BASH_FUNC_*; "
                "define the function without exporting it"
            )
        if exports_functions:
            return (
                "the command defines a shell function and turns allexport on (set -a, "
                "set -o allexport), which exports the function, so a pre-approved script "
                "started afterwards runs it in place of the command of that name; drop "
                "one of the two"
            )
        braced = next(filter(None, map(brace_declared_word, [*ran, *trap_ran])), None)
        if braced is not None:
            declarer, word = braced
            return (
                f"`{declarer}` is given {word}, a brace list bash expands before the "
                "builtin reads it, so the names and options it passes, a refused variable "
                "or -f among them, cannot be checked; write each word out"
            )
        builtin_assigned = next(filter(None, map(builtin_assigned_environment, builtins)), None)
        if builtin_assigned is not None:
            program, name, reach = builtin_assigned
            return (
                f"`{program}` assigns {name}, which {reach}. The builtin names the "
                "variable as an operand rather than as a NAME=value word, and the new "
                "value reaches every later command the same way -- HOME, PATH and the "
                "GIT_CONFIG_* settings env are already exported -- so read, mapfile, "
                "readarray, printf -v, a for or select loop's name, getopts and wait -p "
                "are refused on these names wherever they are written, in the text an "
                "eval runs too; use another "
                "variable name"
            )
        subscript = builtin_subscript_environment(builtin)
        if subscript is not None:
            name, reach = subscript
            return (
                f"`{builtin[0]}` is given an array subscript naming {name}, which {reach}. "
                f"bash evaluates the subscript as arithmetic, so `a[{name}=1]` assigns "
                f"{name} with no NAME=value word; use another variable name"
            )
        let_named = next(filter(None, map(let_named_environment, builtins)), None)
        if let_named is not None:
            name, reach = let_named
            return (
                f"a `let` expression names {name}, which {reach}. Each of let's "
                f"operands is arithmetic, so `let x={name}=1` assigns {name} as surely "
                f"as `let {name}=1` does, and the new value reaches every later "
                "command -- HOME, PATH and the GIT_CONFIG_* settings env are already "
                "exported -- so a let naming these is refused; use another variable name"
            )
        declarer, attribute_named = next(
            (
                (each[0], found)
                for each in builtins
                if (found := attribute_named_environment(each, named_tokens)) is not None
            ),
            ("", None),
        )
        if attribute_named is not None:
            attribute, name, reach = attribute_named
            return (
                f"`{declarer} {attribute}` gives a variable the integer (-i) or "
                f"reference (-n) attribute, and the command also names {name}, which "
                f"{reach}. After `declare -i n`, `n={name}=1` assigns {name} as "
                f"arithmetic, and after `declare -n r={name}`, `r=x` assigns {name} "
                "itself, with no NAME=value word for it either way. On a command that "
                f"declares either attribute any mention of {name} is refused, even "
                "one that only reads it; use another variable name, or leave the "
                "attribute off"
            )
        for word, twin in invocation.assigned:
            # export, local and every other program already have their
            # arguments read as command strings by unlisted_program_command();
            # an assignment before the name, or standing alone, is no argument
            # of anything, so its value is read here.
            value = assignment_substitution(word, twin)
            if value is None:
                continue
            try:
                # The value is read with the outer quotes already removed,
                # so `x="$(echo \")"` leaves a lone `"` bash never saw as a
                # quote; a value that cannot be split that way is skipped,
                # as unlisted_program_command() skips such a string.
                tokenize(strip_comments(value))
            except ValueError:
                continue
            reason = refusal(value, cdpath=cdpath, changed=before)
            if reason is not None:
                return (
                    f"{word} runs `{value}` before it stores the output, and that "
                    f"command is refused here on its own: {reason}. Double quotes "
                    "around a $(...) or backtick substitution keep its output one "
                    "word, but bash still runs the command inside, so saving it in a "
                    "variable is read as though the command stood alone"
                )
        for value in redirected:
            try:
                tokenize(strip_comments(value))
            except ValueError:
                continue
            reason = refusal(value, cdpath=cdpath, changed=before)
            if reason is not None:
                return (
                    f"the redirection word `{value}` runs its command first, and that "
                    f"command is refused here on its own: {reason}. Double quotes "
                    "around a $(...) or backtick substitution keep its output one "
                    "word, but bash still runs the command inside, so a here-string "
                    "or a redirection target is read as though the command stood alone"
                )
        value = name_substitution(invocation)
        if value is not None and len(value) >= len(command):
            # A whole command that is one backtick pair reads back as the
            # same name; the rest of this scan reads that one (#958).
            value = None
        if value is not None:
            try:
                tokenize(strip_comments(value))
            except ValueError:
                value = None
        reason = refusal(value, cdpath=cdpath, changed=before) if value is not None else None
        if reason is not None:
            return (
                f"`{value}` runs its command first, and that command is refused here "
                f"on its own: {reason}. Double quotes around a $(...) or backtick "
                "substitution keep its output one word, but bash still runs the "
                "command inside, so a quoted substitution that opens a command or a "
                'list value (`x=("$(...)")`) is read as though the command stood alone'
            )
        if invocation.words and invocation.words[0] in EXPORT_FAMILY:
            # Every word after the name is a candidate assignment
            # assigned_environment() already tests by content; this is
            # the one shape -- a live `$` or backtick with nothing before
            # it -- content alone cannot decide (see
            # opaque_assignment_prefix()), so it is scoped to exactly the
            # position that reaches a child's environment: this family's
            # own arguments, read as NAME=value only after bash has
            # already expanded them.
            for word, twin in zip(invocation.words[1:], invocation.twins[1:], strict=True):
                if opaque_assignment_prefix(word, twin):
                    return (
                        f"{word} opens with a `$` or a backtick bash expands before "
                        f"{invocation.words[0]} ever reads it as an argument, so the name "
                        "it assigns cannot be read here at all -- `export "
                        "$'GIT_EXTERNAL_DIFF=./evil'` is one word to bash, with nothing "
                        "before the `$` for a plain-identifier prefix test to read, and "
                        "it exports exactly what `export GIT_EXTERNAL_DIFF=./evil` does. "
                        "A word whose assigned name this scan cannot read as typed at "
                        "all is refused rather than assumed clear of REFUSED_ENVIRONMENT; "
                        "write the assignment as a literal NAME=value word instead"
                    )
        for position in name_positions(invocation):
            candidate = (
                invocation.name if position == 0 else invocation.words[position]
            )
            if brace_would_expand(candidate):
                return (
                    f"{candidate} carries a brace that bash expands before the command "
                    "runs, and it is a word this scan reads as the command's name behind "
                    "a wrapper's own options: `{,git} diff --no-index a b` drops the "
                    "empty word and runs git, `{,shellcheck} ./.env` runs the linter, and "
                    "`env -i {,git} diff --no-index a b` hides the same trick behind "
                    "env's own `-i` -- so which command this segment runs cannot be read "
                    "from the word as typed; write the command's name out in full"
                )
        path = spelled_wrapper_path(invocation)
        if path is not None:
            typed, read, wrapper = path
            return (
                f"{typed} is the wrapper {wrapper} to Claude Code's matcher, which "
                "cuts the word as typed at its last / or \\ and steps over it, so the "
                "allow rule matched only the words after it -- but bash reads the "
                f"word as {read} and runs whatever file that names: one the session "
                "wrote can read or write anything with no prompt, and one that does "
                "not exist still leaves a redirection on the command truncating its "
                f"target. Only {wrapper}, /usr/bin/{wrapper} and /bin/{wrapper}, typed "
                f"with no quote or backslash, are read as the wrapper; write `{wrapper}` "
                "instead"
            )
        relocated = wrapper_chdir(invocation)
        if relocated is not None:
            return (
                f"{relocated} changes the working directory a wrapper's command runs "
                "from before this scan ever decides whether that command is `git` or "
                "another gated name -- GNU env documents `-C DIR`/`--chdir=DIR` for "
                "exactly that -- so every operand read after it is read as though the "
                "command still ran inside this checkout while it did not: `env -C "
                "/tmp/other git diff` reaches the allow-listed `git diff` and prints "
                "another repository's unstaged content past operands that name nothing "
                "this hook refuses. A wrapper that relocates its command is refused "
                "outright rather than validated against a path this scan cannot resolve"
            )
        fed = xargs_fed_command(invocation)
        if fed is not None:
            return (
                f"xargs runs `{fed}` with words it reads from standard input (or "
                "from the file -a names) added to the ones written here, so the "
                f"operands `{fed}` receives are not in this string and none of them "
                "can be checked -- `xargs git diff <list.txt` prints a key when "
                "list.txt names /dev/null and ./cosign.key -- and an allow rule for "
                f"`{fed}` matches it behind xargs as readily as on its own, so nothing "
                "prompts either. Name the operands in the command itself instead "
                "(xargs in front of a command no allow rule covers, such as `xargs "
                "echo`, is not refused)"
            )
        hidden = opaque_wrapper_command(invocation)
        if hidden is not None:
            wrapper, gated = hidden
            return (
                f"{wrapper} runs `{gated}` where this scan cannot check it: either "
                "behind a program Claude Code's matcher does not step over (flock, "
                "watch, taskset, chrt, unshare, ionice, find, systemd-run, bwrap, "
                "nsenter, flatpak-spawn), whose own options can move the command out "
                "of this checkout (`unshare --wd`, `find -execdir`, `bwrap --chdir`, "
                "`nsenter --wd`, `flatpak-spawn --directory`, `systemd-run`, which "
                "starts it in the home folder), hand it "
                "operands that are not in this string (`find "
                "-exec ... {}`) or pass it to `sh -c` as one string (`watch`, `flock "
                "-c`), or inside a command string a wrapper re-splits or hands to a "
                "shell (`env -S '...'`, `sh -c '...'`). Bypass and auto modes prompt "
                "for none of these, so a gated command behind them is refused "
                "whatever its arguments are; run the command on its own instead"
            )
        unlisted = unlisted_program_command(invocation, cdpath, before)
        if unlisted is not None:
            program, inner, reason = unlisted
            return (
                f"{program} runs `{inner}` as a command of its own, and that command is "
                f"refused here on its own: {reason}. {program} is a program this scan "
                "does not step over, so no allow rule covers what it runs and Claude Code "
                "prompts for it only in the default mode; bypass and auto modes prompt for "
                "nothing, so the command behind it is read as though it stood alone"
            )
        prefix = gated_prefix(invocation)
        if prefix is not None:
            if (
                any(token.startswith(PROCESS_SUBSTITUTION) for token in segment)
                or any(expands_at_runtime(twin) for twin in twins)
            ):
                return (
                    f"a substitution -- $(...), a backtick, <(...) or >(...) -- in "
                    f"`{' '.join(prefix)}` runs the command inside it as part of a string "
                    "the allow rule approved on its prefix alone, and that inner command "
                    "is held to no rule: `podman images >(cat >cosign.pub)` and "
                    "`shellcheck $(>cosign.pub)` truncate the file while the command "
                    "prints as usual; write the inner command as a command of its own"
                )
            redirection = writing_redirection(segment)
            if redirection:
                return (
                    f"{redirection} makes the shell open a file for writing before "
                    f"`{' '.join(prefix)}` runs, which truncates it whatever the command "
                    "then prints; the allow rule for that command matches its prefix and "
                    "the redirection is the rest of the string, so nothing else would "
                    "prompt -- it is the same write this hook refuses for `git diff HEAD "
                    ">cosign.pub`. These commands print to stdout, so read that or pipe it "
                    "(2>&1, >&2, an input redirection, and a redirection on a command no "
                    "allow rule covers are not refused)"
                )
            if prefix[0] == "podman":
                braced = podman_expanding_brace(invocation.words, invocation.twins)
                if braced is not None:
                    return (
                        f"{braced} carries a brace that bash expands before podman runs, "
                        "and the expansion can spell --cpu-profile or --memory-profile "
                        "(`--cpu-pro{f..f}ile` is `--cpu-profile` to podman) while the "
                        "word as typed spells neither; write the word out, and quote a "
                        "--format template ('{{.Names}},{{.Status}}'), which bash then "
                        "leaves alone"
                    )
                globbed = podman_expanding_path(invocation.words, invocation.twins)
                if globbed is not None:
                    return (
                        f"{globbed} is a word bash rewrites into file names before podman "
                        "runs (an unquoted *, ? or [, or a leading ~), and a file named "
                        "`--cpu-profile=cosign.pub` in the working directory turns "
                        "`--cpu-profil*` -- or a bare `*` -- into the profile option that "
                        "overwrites cosign.pub; write the word out, or quote a pattern "
                        "podman should see literally ('fedora*')"
                    )
                extglob = podman_extglob_word(positions, tokens, masked)
                if extglob is not None:
                    return (
                        f"{extglob}( is an extglob pattern: with `shopt -s extglob` on, "
                        "which Fedora's bash-completion sets, bash reads it as one word and "
                        "matches it against the working directory the way `*` is, so "
                        "`podman images @(--cpu-profile=cosign.pub)` reaches podman as the "
                        "profile option beside a file of that name; write the word out"
                    )
                option = podman_profile_option(invocation.words)
                if option is not None:
                    return (
                        f"{option} makes podman open the path it names for writing and "
                        "dump a pprof profile into it, which truncates the file whatever "
                        f"`{' '.join(prefix)}` then prints; podman takes --cpu-profile and "
                        "--memory-profile after the subcommand, so the allow rule matches "
                        "the prefix and nothing prompts -- it is the write this hook "
                        f"refuses for `{' '.join(prefix)} >cosign.pub`, spelled as an "
                        "option. Run the command without the profile option"
                    )
            if prefix[0] == "skopeo":
                option = skopeo_config_option(invocation.words)
                if option is not None:
                    return (
                        f"{option} hands skopeo a registries file of the caller's "
                        "choosing, which skopeo parses as TOML before it contacts a "
                        "registry and quotes back on error -- `--registries-conf ./.env` "
                        "prints the .env's key and value -- and re-points where image "
                        "names resolve, the reach CONTAINERS_REGISTRIES_CONF= is refused "
                        f"for; the `{' '.join(prefix)}` allow row matches the prefix, so "
                        "nothing prompts. Run the command without the option"
                    )
            if prefix[0] == "gh":
                env_filter = gh_jq_env_filter(invocation.words, invocation.twins)
                if env_filter is not None:
                    return (
                        f"the --jq filter {env_filter} runs in gojq, whose `env` "
                        "builtin and `$ENV` are the whole process environment, so "
                        "`gh label list --json name --jq env` prints GH_TOKEN and every "
                        f"other exported variable under the `{' '.join(prefix)}` allow "
                        "row with no prompt, and no Read(...) deny rule stands in front "
                        "of a variable. A filter naming `env` is refused wherever it "
                        "stands in the filter, a quoted string included, and so is a "
                        "filter bash rewrites before gh sees it (a brace, an unquoted "
                        "glob, a leading ~). Name the fields you want instead: "
                        "--jq '.[].name'"
                    )
            if invocation.assignments:
                # Any name, not only a REFUSED_ENVIRONMENT one: a variable set
                # on a gated command is nothing an ordinary lint or inspection
                # run needs, so the position is enough to refuse it and the
                # name list does not have to be complete for this spelling.
                # The name list is what covers the spellings that are *not* in
                # this position -- an `export` in another command of the
                # string -- where a rule on any name would refuse `x=1; podman
                # images` and every other ordinary compound command.
                return (
                    f"{invocation.assignments[0]}= before `{' '.join(prefix)}` is an "
                    "environment the command runs under, and for these commands that "
                    "changes what runs or where it goes -- PYTHONPATH= puts a module of "
                    "its own ahead of the audit's imports, LD_PRELOAD= loads code before "
                    "a line is linted, GH_HOST= sends the token elsewhere, "
                    "CONTAINERS_CONF= re-points podman; run the command without the "
                    "assignment (a git invocation is not affected by this rule, and the "
                    "names that reach one are refused by REFUSED_ENVIRONMENT wherever "
                    "they are written)"
                )
            if prefix == ("shellcheck",):
                reason = shellcheck_refusal(invocation, segment, twins)
                if reason is not None:
                    return reason
            if prefix == ("hadolint",):
                reason = hadolint_refusal(invocation, segment, twins)
                if reason is not None:
                    return reason
            if prefix == ("just", "--fmt", "--check"):
                reason = just_refusal(invocation, segment, twins)
                if reason is not None:
                    return reason
            continue
        arguments = git_arguments(invocation)
        if arguments is None:
            continue
        for token in segment:
            if token.startswith(PROCESS_SUBSTITUTION):
                return (
                    f"{token} opens a process substitution, which bash replaces with a "
                    "/dev/fd path before git runs; that names a file outside the "
                    "checkout without spelling --no-index or an absolute path, and the ) "
                    "that closes it hides every later operand from this check"
                )
            if brace_would_expand(token):
                return (
                    f"{token} carries a brace that bash expands before git runs, and "
                    "the expansion can spell --output, --no-index, -O or a path outside "
                    "the checkout that none of the other tests see in the word as typed; "
                    "a brace with no comma and no .. after it before a }, such as "
                    "HEAD@{1}, is a literal to bash and is not refused, while a .. "
                    "between two reflog entries (HEAD@{2}..HEAD@{1}) is refused with "
                    "the rest, so write HEAD~2..HEAD~1 instead"
                )
        globbed = git_expanding_glob(invocation)
        if globbed is not None:
            return (
                f"{globbed} carries an unquoted *, ? or [ that bash expands into file "
                "names before git runs, and a file the session wrote can be named "
                "--output=cosign.pub or .env: `git diff HEAD --outp*` then reaches git "
                "as --output=cosign.pub and overwrites it, while the word as typed "
                "spells no option the gate reads. Spell the file out, or quote the "
                "pattern so git globs it itself (`git diff -- 'tests/*.py'` is not "
                "refused, and neither is a glob on another command of the same string)"
            )
        # The redirection and `$` rules below are the allow rows' reach: a
        # subcommand no row covers raises Claude Code's own prompt, so they
        # would refuse `git commit -m "$(cat <<'EOF' ...)"` for nothing (#537).
        # The option and operand rules after them still read every git
        # invocation.
        listed = not unlisted_git_subcommand(invocation)
        for index, token in enumerate(segment if listed else ()):
            if not REDIRECTION.match(token):
                continue
            target = segment[index + 1] if index + 1 < len(segment) else ""
            descriptor = (
                segment[index - 1]
                if index > 0 and DESCRIPTOR.match(segment[index - 1])
                else ""
            )
            if redirection_writes_a_path(token, target):
                return (
                    f"{descriptor}{token}{target} makes the shell open {target or 'its target'} for "
                    "writing before git runs, which truncates the file whatever git then "
                    "prints -- the same write --output makes, in the shell's own spelling, "
                    "and one bash accepts before the command name as readily as after it; "
                    "git diff and git log print to stdout, so read that instead (2>&1, "
                    ">&2, an input redirection from a file inside the checkout, and a "
                    "redirection on another command of the same string are not refused)"
                )
        target = unsafe_reading_redirection(segment, twins) if listed else None
        if target is not None:
            return (
                f"<{target} hands git a file on standard input, and git log, git diff "
                "and git show --stdin read it as a list of revisions and stop at the "
                "first line that is not one with `fatal: bad revision '<that line>'` "
                "-- the first NAME=value line of a .env, value included -- so a "
                "redirection from a file that leaves the checkout, or that carries one "
                "of the shapes the Read(./cosign.key), Read(./.env) and Read(**/*.pem) "
                "deny rules in .claude/settings.json name, prints a line of it back; "
                "redirect from a file inside the checkout, spelled out in full "
                "(</dev/null and a here-string are not refused)"
            )
        for token, twin in zip(segment if listed else (), twins if listed else (), strict=True):
            if expands_at_runtime(twin):
                return (
                    f"{token} carries a $ or a backtick that bash acts on, so the word "
                    "git runs is built at runtime -- from a variable, a $(...) or "
                    "backtick substitution, or a $'...' escape -- and the gate reads "
                    "words as typed; bash would rebuild them, and the rebuilt word can "
                    "spell --output, --no-index, -O or a path outside the checkout that "
                    "no test here sees; write the argument out literally (a "
                    "single-quoted literal such as --format='%h $x' is not refused, and "
                    "neither is a $ on another command of the same string)"
                )
        option = global_refusal(arguments)
        if option is not None:
            return (
                f"{option} rewrites git's configuration or its repository before the "
                "subcommand runs, which reaches past what the allow list describes"
            )
        subcommand = git_subcommand(arguments)
        for token in arguments:
            if subcommand.startswith("difftool") and difftool_runs_command(token):
                return (
                    f"{token} makes git difftool run a command of its own for each "
                    "changed file, through the shell; difftool starts with diff, so "
                    "the git diff:* allow row would run it with no prompt (run git "
                    "diff instead, or difftool with a --tool configured in the "
                    "checkout)"
                )
            if refused_long(token) or refused_short(token):
                return (
                    f"{token} lets git read or write a file the index does not hold, "
                    "which the Read(./cosign.key), Read(./.env) and Read(**/*.pem) deny "
                    "rules in .claude/settings.json exist to prevent"
                )
            if unsafe_operand(token):
                return (
                    f"{token} names a path outside the checkout; git diff implies "
                    "--no-index for operands like it, which reads any file on disk"
                )
    grouped = grouped_redirection(tokens, masked, raws)
    if grouped is not None:
        kind, redirection, closer, gated = grouped
        if kind == "call write":
            return (
                f"{redirection} is written on a call of the shell function `{closer}`, "
                f"whose body runs `{gated}`, and bash applies a redirection written on "
                "the call to every command the body runs, so the shell opens the file "
                "for writing before the body runs and truncates it whatever the "
                "command then prints: `f() { git diff HEAD; }; f >.env` truncates the "
                "file that `git diff HEAD >.env` would (#1045). Read the output on "
                "stdout, or pipe it (2>&1, >&2 and a call of a function with no gated "
                "command in it are not refused)"
            )
        if kind == "call read":
            return (
                f"{redirection} is written on a call of the shell function `{closer}`, "
                f"whose body runs `{gated}`, and bash hands that file to every command "
                f"the body runs on standard input, so `{gated}` reads it exactly as it "
                "would with the redirection written on the command itself: `f() { git "
                "log --stdin; }; f <.env` prints the first line that is not a revision "
                "(#1045). A file that leaves the checkout, or that carries one of the "
                "shapes the Read(./cosign.key), Read(./.env) and Read(**/*.pem) deny "
                "rules in .claude/settings.json name, is refused there and so here; "
                "redirect from a file inside the checkout, spelled out in full "
                "(</dev/null and a here-string are not refused)"
            )
        if kind == "eval write":
            return (
                f"{redirection} is written on an eval whose text runs `{gated}`, and bash "
                "opens a redirection written on eval before eval reads its text, so every "
                "command the text runs writes to that file and the shell truncates it "
                "whatever the command then prints: `eval git diff HEAD >.env` and `eval "
                "'git diff HEAD' >.env` truncate the file that `git diff HEAD >.env` "
                "would (#1050). Read the output on stdout, or pipe it (2>&1, >&2 and an "
                "eval with no gated command in its text are not refused)"
            )
        if kind == "eval read":
            return (
                f"{redirection} is written on an eval whose text runs `{gated}`, and bash "
                "hands that file to every command the text runs on standard input, so "
                f"`{gated}` reads it exactly as it would with the redirection written on "
                "the command itself: `eval 'git log --stdin' <.env` prints the first line "
                "that is not a revision (#1050). A file that leaves the checkout, or that "
                "carries one of the shapes the Read(./cosign.key), Read(./.env) and "
                "Read(**/*.pem) deny rules in .claude/settings.json name, is refused there "
                "and so here; redirect from a file inside the checkout, spelled out in full "
                "(</dev/null and a here-string are not refused)"
            )
        if kind == "write":
            return (
                f"{redirection} is written after the `{closer}` that ends a group holding "
                f"`{gated}`, and bash applies a redirection written there to every command "
                "inside the group, so the shell opens the file for writing before "
                f"`{gated}` runs and truncates it whatever the command then prints: "
                "`{ git diff HEAD; } >cosign.pub` is the write this hook refuses for "
                "`git diff HEAD >cosign.pub`, with braces around it. Bypass and auto "
                "modes prompt for nothing, so the group is held to the rule its command "
                "is (#1019); read the output on stdout, or pipe it (2>&1, >&2 and a "
                "redirection after a group with no gated command in it are not refused)"
            )
        return (
            f"{redirection} is written after the `{closer}` that ends a group holding "
            f"`{gated}`, and bash hands that file to every command inside the group on "
            f"standard input, so `{gated}` reads it exactly as it would with the "
            "redirection written on the command itself: git log --stdin prints the "
            "first line that is not a revision, shellcheck prints the source line "
            "above each diagnostic, and just prints the line it could not parse. A file that leaves the checkout, or that carries one of "
            "the shapes the Read(./cosign.key), Read(./.env) and Read(**/*.pem) deny "
            "rules in .claude/settings.json name, is refused there and so here (#1019); "
            "redirect from a file inside the checkout, spelled out in full (</dev/null "
            "and a here-string are not refused)"
        )
    opened = exec_reading_redirection(tokens, masked, raws)
    if opened is not None:
        redirection, gated = opened
        return (
            f"{redirection} is written on an exec that may keep the shell (it runs no command, or "
            "its command fails under shopt -s execfail), and bash then opens that file for the shell itself, so every later command of the string "
            f"inherits it: `{gated}` reads it on standard input, or through the "
            "descriptor with <&3, exactly as it would with the redirection written on "
            "the command itself, and git log --stdin prints the first line that is not "
            "a revision. A file that leaves the checkout, or that carries one of the "
            "shapes the Read(./cosign.key), Read(./.env) and Read(**/*.pem) deny rules "
            "in .claude/settings.json name, is refused there and so here (#1024); "
            "redirect the command itself from a file inside the checkout, spelled out "
            "in full (exec </dev/null is not refused)"
        )
    return shell_fed_refusal(shell_fed, cdpath, entered)


# The allow rows that start the interpreter, by the words each one opens
# with. Python puts a directory ahead of the standard library on sys.path
# before the first line of any of them runs: the working directory for `-m`,
# the script's own directory for `maintenance_audit.py` and
# `format_markdown_tables.py`, and `tests/` too once `unittest discover -s
# tests` starts importing. A module file there named after one the command
# imports -- `unittest.py`, `json.py`, `__future__.py` -- is imported in its
# place, and discover imports every `test*.py` in `tests/` whatever git
# thinks of it. So a file the session wrote itself runs as Python under a
# command the settings file allows unprompted, where no `deny` row is ever
# consulted: `Read(./cosign.key)` binds the Read tool, not an `open()`.
# PYTHONPATH is refused in REFUSED_ENVIRONMENT for the same reach; this is
# that reach with no variable at all. untracked_import_refusal() holds these
# rows to modules the index holds, which is what a reviewer can see in the
# diff. tests/test_git_diff_gate.py checks that every allow row starting
# `python3` begins with one of these.
PYTHON_ROWS = (
    ("python3", "-m", "unittest"),
    ("python3", "-m", "coverage"),
    ("python3", "maintenance_audit.py"),
    ("python3", "format_markdown_tables.py"),
)

# The directories, relative to where the command runs, that those rows put
# on sys.path.
IMPORT_DIRECTORIES = (".", "tests")

# Commands that move the shell before a later command of the same string
# runs, so the directory untracked_import_refusal() reads would not be the
# one the interpreter starts in.
DIRECTORY_CHANGERS = frozenset({"cd", "pushd", "popd"})


def python_row(invocation: Invocation) -> tuple[int, tuple[str, ...]] | None:
    """Where in `words` a PYTHON_ROWS entry starts and the entry, or None."""
    for start in name_positions(invocation):
        candidates = [
            bare(invocation.words[start]).rsplit("/", 1)[-1],
            *invocation.words[start + 1 :],
        ]
        for row in PYTHON_ROWS:
            if tuple(candidates[: len(row)]) == row:
                return start, row
    return None


def relocated_before(invocation: Invocation, start: int) -> str | None:
    """The wrapper option ahead of position `start` that moves the command
    to another directory (`env -C tests`, `env --chdir=tests`), or None.
    Read from `invocation.name` at position 0 for the reason
    wrapper_chdir() gives."""
    for index in range(start):
        token = invocation.name if index == 0 else invocation.words[index]
        if wrapper_relocates(token):
            return token
    return None


def importable_names(directory: Path, seen: set[str] | None = None) -> list[Path]:
    """The files under `directory` an `import` could load: a module file
    whose name is an identifier followed by one of the interpreter's import
    suffixes (`.py`, `.pyc`, an extension module), in `directory` or in any
    subdirectory reached through identifier-named directories. A directory
    with no `__init__` is still a namespace package whenever no module of
    that name comes later on sys.path, and `from yaml import CSafeLoader`
    then imports `yaml/CSafeLoader.py` from it -- which is what the test
    suite's optional PyYAML import does on a host without PyYAML, CI among
    them. So every such directory is read, not only packages. `seen` holds
    the real paths already read, so a symlink back up the tree ends."""
    suffixes = importlib.machinery.all_suffixes()
    seen = set() if seen is None else seen
    found: list[Path] = []
    real = os.path.realpath(directory)
    if real in seen:
        return found
    seen.add(real)
    try:
        entries = sorted(os.scandir(directory), key=lambda entry: entry.name)
    except OSError:
        return found
    for entry in entries:
        if entry.is_dir():
            if entry.name.isidentifier():
                found.extend(importable_names(Path(entry.path), seen))
        elif any(
            entry.name.endswith(suffix) and entry.name[: -len(suffix)].isidentifier()
            for suffix in suffixes
        ):
            found.append(Path(entry.path))
    return found


def untracked_imports(cwd: Path) -> list[str] | None:
    """The importable files in IMPORT_DIRECTORIES under `cwd` that the index
    does not hold, as paths relative to `cwd`; None when git cannot list the
    index there. A staged file is in the index, so `git add` -- which
    prompts -- is how a new test module is shown to a person first."""
    listed = subprocess.run(
        ["git", "ls-files", "-z", "--", *IMPORT_DIRECTORIES],
        cwd=cwd,
        capture_output=True,
        check=False,
    )
    if listed.returncode != 0:
        return None
    tracked = {os.fsdecode(path) for path in listed.stdout.split(b"\0") if path}
    # One `seen` for both walks: `tests/` is read once, under the spelling
    # the index uses, and not again through a symlink back up the tree.
    seen: set[str] = set()
    untracked: list[str] = []
    for directory in IMPORT_DIRECTORIES:
        for path in importable_names(cwd / directory, seen):
            relative = path.relative_to(cwd).as_posix()
            if relative not in tracked:
                untracked.append(relative)
    return untracked


def untracked_import_refusal(command: str, cwd: Path) -> str | None:
    """Why a PYTHON_ROWS command is blocked by the files around it, or None.

    refusal() reads the command as typed. What these rows run also depends on
    the files in the directory they start in, so this reads that directory:
    a row is refused while any file it could import from IMPORT_DIRECTORIES is
    missing from the index, and wherever the string moves the shell first,
    since the directory read here would not be the one Python starts in.
    """
    try:
        command = join_continuations(strip_comments(drop_quoted_heredoc_bodies(command)))
        tokens = tokenize(command)
        masked = tokenize(mask_quotes_stripped(command))
        raws = raw_words(command)
    except ValueError:
        return None  # refusal() has refused it already
    if len(tokens) != len(masked) or len(tokens) != len(raws):
        return None
    invocations = [
        command_words(
            [tokens[index] for index in positions],
            [masked[index] for index in positions],
            [raws[index] for index in positions],
        )
        for positions in segment_positions(tokens, masked)
    ]
    rows = [(invocation, python_row(invocation)) for invocation in invocations]
    started = [found[1] for _, found in rows if found is not None]
    if not started:
        return None
    shown = " ".join(started[0])
    for invocation, found in rows:
        moved = bool(invocation.words) and invocation.words[0] in DIRECTORY_CHANGERS
        if moved or (found is not None and relocated_before(invocation, found[0])):
            return (
                f"`{shown}` runs in a directory this string changes first, and what "
                "that command imports depends on the files in the directory it starts "
                "in, which this hook reads from the directory the session is in; run "
                "it on its own, from the directory it is written for"
            )
    untracked = untracked_imports(cwd)
    if untracked is None:
        return (
            f"`{shown}` imports from the directory it starts in, and git cannot list "
            f"the index at {cwd}, so which of its modules the index holds cannot be "
            "checked"
        )
    if untracked:
        return (
            f"`{shown}` would import from {', '.join(untracked)}, which the index does "
            "not hold. Python puts the working directory, the script's directory and "
            "`tests/` ahead of the standard library, so a module file there named "
            "`unittest.py`, `json.py` or `__future__.py` runs in place of the real one, "
            "and `unittest discover` imports every `test*.py` it finds -- a file the "
            "session wrote runs under a command allowed with no prompt, where no deny "
            "rule is consulted. Stage the file with `git add` (which asks first), or "
            "remove it, and run the command again"
        )
    return None


def budgeted_refusal(command: str) -> str | None:
    """refusal() under a deadline of REFUSAL_BUDGET_SECONDS (#784).

    The nested refusal() calls unlisted_program_command() makes share it.
    """
    global _deadline
    _deadline = time.monotonic() + REFUSAL_BUDGET_SECONDS
    try:
        return refusal(command)
    except OverBudget as exc:
        return str(exc)
    finally:
        _deadline = None


def main() -> int:
    try:
        payload = json.load(sys.stdin)
    except (json.JSONDecodeError, UnicodeDecodeError):
        print("gate_git_diff: hook input is not JSON", file=sys.stderr)
        return 2
    if payload.get("tool_name") != "Bash":
        return 0
    command = payload.get("tool_input", {}).get("command", "")
    if not isinstance(command, str):
        print("gate_git_diff: Bash command is not a string", file=sys.stderr)
        return 2
    global _session_outside
    _session_outside = None
    where = payload.get("cwd")
    if isinstance(where, str) and where:
        root = checkout_root()
        session = os.path.realpath(where)
        if session != root and not session.startswith(root + os.sep):
            _session_outside = where
    reason = budgeted_refusal(command)
    if reason is None:
        reason = untracked_import_refusal(
            command, Path(where) if isinstance(where, str) and where else Path.cwd()
        )
    if reason is None:
        return 0
    print(f"Refused: {reason}.", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main())
