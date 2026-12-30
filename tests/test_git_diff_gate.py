"""Join `.claude/hooks/gate_git_diff.py` to the permission model it completes.

`.claude/settings.json` allows `Bash(git diff:*)` and `Bash(git log:*)` and
denies reading `cosign.key`, `.env` and the key patterns. The second claim is
only true of the first while `git` cannot open a path itself, and by default
it can -- `--no-index` reads any file on disk and `--output` writes one. The
hook is what closes that, so three things have to hold together and none of
them is visible from the others:

1. the hook refuses the arguments that reach outside the index, and leaves
   ordinary `git diff` / `git log` alone -- a gate that refuses everything
   gets switched off, which is the same as not having one;
2. `.claude/settings.json` still registers it, and `.gitignore` still ships
   the file, because a registration pointing at a file the repository does
   not contain is a check that silently never runs;
3. `docs/SECURITY-AI.md` still names it in the section that lists what is
   enforced rather than trusted.

The first test in ReachTests runs the real `git` to show the primitive the
hook exists for is not hypothetical. If a future git stops diffing arbitrary
paths, that test fails and this module can shrink -- which is worth knowing
rather than assuming.
"""

from __future__ import annotations

import fnmatch
import importlib.machinery
import importlib.util
import io
import json
import os
import re
import shlex
import shutil
import signal
import string
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
HOOK = ROOT / ".claude/hooks/gate_git_diff.py"
SETTINGS = ROOT / ".claude/settings.json"
GITIGNORE = ROOT / ".gitignore"
DOC = ROOT / "docs/SECURITY-AI.md"


def load_hook():
    """Import the hook by path: it sits outside the package, like the tool
    that runs it does."""
    spec = importlib.util.spec_from_file_location("gate_git_diff", HOOK)
    if spec is None or spec.loader is None:
        raise AssertionError(f"{HOOK} cannot be imported as a module")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


gate = load_hook()


# Commands the hook has to refuse, each with the reach that earns the refusal.
REFUSED_COMMANDS = (
    ('echo "$(git diff --no-index /dev/null .env)"', "bash runs the substitution before echo prints anything"),
    ('echo "x $(git log >cosign.pub) y"', "the substitution's redirection truncates the file"),
    ('echo "`git diff --no-index /dev/null .env`"', "a backtick substitution inside double quotes runs the same way"),
    ('printf %s "$(git log >cosign.pub)"', "printf's argument is substituted before printf runs"),
    ('grep foo "$(git log >cosign.pub)"', "so is grep's"),
    ('rg x "$(git diff --no-index /dev/null .env)"', "and a text searcher's"),
    ('gh pr comment 807 --body "$(git diff --no-index /dev/null .env)"', "a prose value's substitution runs before gh starts"),
    ('gh pr comment 807 -b"$(git log >cosign.pub)"', "attached to the short option too"),
    ("gh pr create -tx 'git diff --no-index /dev/null .env'", "the title x is attached, so the next word is not the title"),
    ("gh pr view 807 b 'git diff --no-index /dev/null .env'", "a positional word starting with b is no option, and gives the next word no prose value"),
    ("./gh pr create --title 'git diff --no-index /dev/null .env'", "a gh spelled as a path is some other file, read like any program"),
    ("rg --pre 'git diff --no-index /dev/null .env' x docs", "ripgrep runs the --pre program on each file it searches"),
    ("rg --hostname-bin='git diff --no-index /dev/null .env' x", "ripgrep runs the --hostname-bin program for its hyperlinks"),
    ("ag --pager='git diff --no-index /dev/null .env' x", "ag starts its pager through the shell"),
    ("ag --pag='git diff --no-index /dev/null .env' x", "ag takes an unambiguous prefix of --pager"),
    ("rg -e -- --pre='git diff --no-index /dev/null .env' x", "-e takes the `--` as its pattern, so --pre is still an option"),
    ("./rg 'git diff --no-index /dev/null .env' docs", "a searcher spelled as a path is some other file"),
    ("git diff --no-index /dev/null ./cosign.key", "reads any file on disk"),
    ("git diff --no-index a b", "reads any file on disk"),
    ("git diff --output=/tmp/out --no-index a b", "writes any file"),
    ("git log --output=/tmp/out -1", "writes any file"),
    ("git diff -O/tmp/orderfile", "reads a further path"),
    ("git diff -aOorder1 --name-only", "reads a further path, with -O clustered behind -a"),
    ("git diff -aO order1", "reads a further path, with -O last in a cluster"),
    ("git log -pO order1", "reads a further path from git log, clustered"),
    ("git diff --ext-diff", "runs a configured external program"),
    ("git diff -- ../sibling/cosign.key", "names a path outside the checkout"),
    ("git diff -- /etc/shadow", "names an absolute path"),
    ("git log > /tmp/anywhere", "redirects into a path outside the checkout"),
    ("git diff HEAD >cosign.pub", "truncates the file the shell opens before git runs"),
    ("git diff > out.patch", "truncates a file in the checkout the same way"),
    ("git log -1 >> out", "appends to a file the shell opens before git runs"),
    ("git diff 2>err", "opens a file for stderr before git runs"),
    ("git diff &>/dev/null", "opens a path for both streams before git runs"),
    ("git diff HEAD >| x", "opens a path past noclobber before git runs"),
    ("git diff HEAD >&cosign.pub", "opens a path in the older &> spelling"),
    ("git diff HEAD <>cosign.pub", "opens a path read-write, creating it"),
    ("git diff HEAD > .claude/settings.json", "truncates the permission table"),
    ("git diff HEAD 2>&1 >cosign.pub", "hides a writing redirection behind a descriptor one"),
    (">cosign.pub git diff HEAD", "truncates the file with the redirection written first"),
    ("git status; >cosign.pub git diff HEAD", "hides the redirection-first form behind an allowed prefix"),
    ("2>err git log -1", "opens a file for stderr with the redirection written first"),
    (">> out git log HEAD", "appends with the redirection written first"),
    ("FOO=bar >out git diff HEAD", "writes with the redirection between an assignment and git"),
    (">/tmp/anywhere git log", "redirects outside the checkout with the redirection written first"),
    (
        ">cosign.pub git diff --no-index /dev/null ./cosign.key",
        "hid --no-index behind a redirection the scan took for the command name",
    ),
    ("git diff ';' >cosign.pub", "hid the redirection behind a quoted separator"),
    ("git diff '|' >cosign.pub", "hid the redirection behind a quoted pipe"),
    ("git diff \\; >cosign.pub", "hid the redirection behind an escaped separator"),
    ("git diff ';' --no-index /dev/null ./cosign.key", "hid --no-index behind a quoted separator"),
    ("git status; {fd}>cosign.pub git diff HEAD", "hid the redirection behind a {name} descriptor"),
    ("git diff HEAD {fd}>cosign.pub", "writes through a {name} descriptor"),
    ("git status; >$(printf cosign.pub) git diff HEAD", "hid the redirection behind a $(...) target"),
    ("git status; >`printf cosign.pub` git diff HEAD", "hid the redirection behind a backtick target"),
    ("git diff -- ~/.aws/credentials ~/.bashrc", "names two home files through a tilde bash expands"),
    ("git diff ~/.bashrc ~/.aws/credentials", "names two home files through a tilde without --"),
    ("git log -p -- ~/.ssh/config", "names a home file through a tilde in git log"),
    ("git diff -- ~root/.bashrc ./LICENSE", "names another user's home file through a tilde"),
    ("git diff $(echo /dev/null) ./cosign.key", "builds a --no-index operand from a substitution"),
    ("git diff `echo /dev/null` ./cosign.key", "builds a --no-index operand from a backtick"),
    ("git diff `printf -- --no-index` ./LICENSE ./cosign.key", "builds --no-index from a backtick"),
    ("git log --outpu$'\\x74'=cosign.pub -1", "builds --output from an ANSI-C escape"),
    ("git diff HEAD --outp*", "builds --output from a glob over a file named for it"),
    ("git diff .env*", "builds two untracked-file operands from a glob"),
    ("git diff -- *", "globs every file in the working directory into an operand"),
    ("env -v git log -1 *", "globs behind a wrapper"),
    ("git log --format=%h?", "carries an unquoted ? bash would expand"),
    ("git diff HEAD -- a[b]", "carries an unquoted [ bash would expand"),
    ("G=/dev/null; git diff $G ./cosign.key", "builds a --no-index operand from a variable"),
    ('git diff "$G" ./cosign.key', "builds an operand from a variable double quotes do not quote"),
    ('git diff "$(echo /dev/null)" ./cosign.key', "builds an operand from a quoted substitution"),
    ("git diff ${G} ./cosign.key", "builds an operand from a braced variable"),
    ("echo x;(git diff --no-index /dev/null ./cosign.key)", "hid git behind a ;( shlex glued"),
    ("true&&(git diff --no-index /dev/null ./cosign.key)", "hid git behind an &&( shlex glued"),
    ("git status && git diff --no-index a b", "hides behind an earlier command"),
    ("echo x | git diff --no-index a b", "hides in a pipeline"),
    ("x=$(git diff --no-index a b)", "hides in a command substitution"),
    # The same substitution in double quotes stays one word with the
    # assignment, and bash still runs it before it stores the output (#955).
    ('x="$(git log --output=x -1)"', "writes x from a quoted substitution saved in a variable"),
    ('x="`git log --output=x -1`"', "the backtick spelling of the same"),
    ('x="$(cd /tmp && git log -p -1)"', "moves git out of the checkout inside the saved substitution"),
    ('x="a $(git log --output=x -1) b"', "the substitution inside a longer quoted value"),
    ('x+="$(git log --output=x -1)"', "an append runs it the same"),
    ('x[0]="$(git log --output=x -1)"', "so does an array element"),
    ('a="$(git log -1)" b="$(git log --output=x -1)"', "the second of two assignments on one line"),
    ('x="$(git log --output=x -1)" true', "an assignment in front of a command runs it too"),
    # A list value puts the quoted substitution where the next command's name
    # would stand, and bash runs it before it fills the array (#958).
    ('x=("$(git log --output=x -1)")', "writes x from a quoted substitution saved in an array"),
    ('x=("`git log --output=x -1`")', "the backtick spelling of the same"),
    ('x=("$(git diff --no-index /dev/null .env)")', "reads .env into an array"),
    ('x+=( "$(git log --output=x -1)" b)', "an append with spaces and a second element"),
    ('declare -a x=("$(git log --output=x -1)")', "a declared array runs it the same"),
    ('x=("$(cd /tmp && git log -p -1)")', "moves git out of the checkout inside the array value"),
    ('"$(git log --output=x -1)"', "a quoted substitution standing as the command's name"),
    ("GIT_EXTERNAL_DIFF=/tmp/evil git diff", "names a program for git to run"),
    ("GIT_DIR=/tmp/other/.git git log", "re-points the repository"),
    ("git -c diff.external=/tmp/evil diff", "injects configuration"),
    ("git --git-dir=/tmp/other/.git log", "re-points the repository"),
    ("git --bare log -p", "names the working directory as the repository"),
    ("git diff --out=/tmp/out", "abbreviates a refused option"),
    ("git diff --outpu{t,t}=/tmp/out HEAD", "brace-expands into --output before git runs"),
    ("git diff --no-inde{x,x} a b", "brace-expands into --no-index before git runs"),
    ("git diff -aO{,}order1", "brace-expands into a clustered -O before git runs"),
    ("git diff {/etc/shadow,x}", "brace-expands into an absolute path before git runs"),
    ("git diff HEAD^#x /etc/passwd", "hides an outside operand behind a mid-word #"),
    ("git diff --stat#x /etc/passwd /dev/null", "hides --no-index operands behind a mid-word #"),
    ("git diff <(true) ./cosign.key", "substitutes a /dev/fd path, so git diff implies --no-index"),
    ("git diff <(true) /etc/passwd", "hides an absolute operand behind the ) of a substitution"),
    ("git diff HEAD >(cat) -- README.md", "substitutes a /dev/fd path for git to write through"),
    ("git log -p <(true)", "substitutes a /dev/fd path into git log"),
    ("shellcheck contrib/aib >cosign.pub", "truncates the trust anchor through an allow-listed linter"),
    ("hadolint Containerfile >.claude/settings.json", "overwrites the permission table through hadolint"),
    ("python3 maintenance_audit.py --skip-upstream >> out", "appends through the allow-listed audit"),
    ("just --fmt --check 2>cosign.pub", "opens a file for stderr through the allow-listed formatter"),
    ("just --fmt --check --justfile ./.env", "prints a .env line back through the allow-listed formatter"),
    ("just --fmt --check -f ./cosign.key", "prints a signing key line back through the short justfile option"),
    ("just --fmt --check --justfile=/home/me/.aws/credentials", "reads a path outside the checkout through the = spelling"),
    ("just --fmt --check -f/etc/shadow", "reads an absolute path through the attached short option"),
    ("just --fmt --check -d /tmp/other -f /tmp/other/justfile", "formats a justfile in another tree"),
    ("just --fmt --check --justfile /dev/stdin < ./.env", "parses a denied file arriving on standard input"),
    ("just --fmt --check -f - < ./cosign.key", "parses a denied file through the - justfile"),
    ("just --fmt --check --justfile-name .env", "searches for a justfile named after a denied file"),
    ("just --fmt --check --justfile-name=.netrc", "searches every directory above the checkout for a home file"),
    ("just --fmt --check -uf.env", "hides -f at the end of a short-option cluster"),
    ("just --fmt --check -nf ./cosign.key", "hides a detached -f value behind a cluster"),
    ("just --fmt --check -ud /tmp/other -f /tmp/other/justfile", "hides -d in a cluster"),
    ("JUST_JUSTFILE=./.env just --fmt --check", "names the justfile through just's own environment variable"),
    ("export JUST_JUSTFILE_NAME=.env; just --fmt --check", "exports the name search from a segment of its own"),
    ("skopeo inspect docker://x &>cosign.pub", "opens a path for both streams through skopeo"),
    ("podman image exists x >|cosign.pub", "opens a path past noclobber through a three-word prefix"),
    ("gh search prs --repo x <>cosign.pub", "opens a path read-write through gh"),
    (">cosign.pub shellcheck contrib/aib", "truncates with the redirection before the linter's name"),
    ("git status; >cosign.pub podman images", "hides the redirection-first form behind an allowed prefix"),
    ("FOO=bar shellcheck contrib/aib >cosign.pub", "writes with an assignment before the linter"),
    ("time shellcheck contrib/aib >cosign.pub", "writes with a keyword before the linter"),
    ("shellcheck contrib/aib {fd}>cosign.pub", "writes through a {name} descriptor on the linter"),
    ("shellcheck $(git ls-files '*.sh') >cosign.pub", "carries the redirection across a substitution"),
    ("echo $(podman images >cosign.pub)", "writes from inside a substitution"),
    ("/usr/bin/shellcheck contrib/aib >cosign.pub", "names the linter by path"),
    ("shellcheck <(printf x) >cosign.pub", "carries the redirection across a process substitution"),
    (">`printf cosign.pub` shellcheck contrib/aib", "hid the linter behind a backtick target"),
    ("command -p shellcheck contrib/aib >cosign.pub", "hid the linter behind a wrapper's option"),
    ("env -v podman images >cosign.pub", "hid podman behind a wrapper's option"),
    ("shellcheck contrib/aib >cosign.pub # ok", "writes before a comment"),
    ("shellcheck contrib/aib '#' >cosign.pub", "writes past a quoted hash"),
    ("podman images >(cat >cosign.pub)", "writes from inside a process substitution argument"),
    (">(cat >cosign.pub) podman images", "writes from a process substitution before the name"),
    ("gh label list <(true)", "hands gh a process substitution"),
    ("shellcheck $(>cosign.pub)", "writes from inside a command substitution argument"),
    ("podman images `printf x >cosign.pub`", "writes from inside a backtick argument"),
    ("hadolint $F", "hands hadolint a word built at runtime"),
    ("PYTHONPATH=/tmp python3 maintenance_audit.py --skip-upstream", "puts a module ahead of the audit's imports"),
    ("LD_PRELOAD=x.so shellcheck contrib/aib", "loads code before the linter runs"),
    ("GH_HOST=other gh label list", "sends the token to another host"),
    ("CONTAINERS_CONF=f podman ps", "re-points podman through its environment"),
    ("2>`printf err` podman images >cosign.pub", "writes past a backtick target before the name"),
    ("shellcheck contrib/aib >(cat) >cosign.pub", "carries the redirection across an output substitution"),
    ("podman images <(true) 2>cosign.pub", "writes stderr past a process substitution"),
    ("shellcheck contrib/aib; { hadolint Containerfile; } >cosign.pub", "writes after a brace group around the linter (#1019)"),
    ("(shellcheck contrib/aib) >cosign.pub", "writes after a subshell around the linter"),
    ("{ shellcheck -; } <.env", "feeds the linter a denied file from after its group"),
    ("shellcheck ./.env", "prints every unexported NAME=value line of a denied file"),
    ("shellcheck ./cosign.key", "prints the signing key's lines back as source lines"),
    ("shellcheck contrib/aib ./cosign.key", "hides the denied file behind a real script"),
    ("shellcheck secrets/.env", "prints a denied shape one directory down"),
    ("shellcheck deploy/tls.pem", "prints a file the Read(**/*.pem) rule denies"),
    ("shellcheck ~/.ssh/id_rsa", "names a home file through a tilde bash expands"),
    ("shellcheck /etc/shadow", "names an absolute path outside the checkout"),
    ("shellcheck ../sibling/cosign.key", "climbs out of the checkout to a denied file"),
    ("shellcheck {contrib/aib,.env}", "brace-expands into a denied file before shellcheck runs"),
    ("shellcheck -s bash ./.env", "hides the denied file behind an option's value"),
    ("shellcheck -e SC2034 -- ./.env", "hides the denied file after an end-of-options word"),
    ("command -p shellcheck ./.env", "hid the denied file behind a wrapper's option"),
    ("shellcheck - < .env", "feeds the denied file to shellcheck on standard input"),
    ("hadolint .env", "prints the start of a denied file's first line in its parse error"),
    ("hadolint cosign.key", "the signing key's deny shape as a hadolint operand"),
    ("hadolint ~/.vault-token", "prints the start of a token outside the checkout"),
    ("hadolint /etc/shadow", "names an absolute path outside the checkout to hadolint"),
    ("hadolint ../x", "climbs out of the checkout through a hadolint operand"),
    ("hadolint --config=.env Containerfile", "hides the denied file in an option's value"),
    ("hadolint -Vc.env Containerfile", "hides the denied file in a value attached to -c behind a flag"),
    ("hadolint --config=/etc/x Containerfile", "an option's value outside the checkout, of no deny shape"),
    ("hadolint -c/etc/x Containerfile", "a value attached to -c outside the checkout, of no deny shape"),
    ("hadolint -c/ Containerfile", "a one-character value attached to -c that leaves the checkout"),
    ("/usr/bin/hadolint /etc/x", "names hadolint by its full path, operand outside the checkout"),
    ("command -p /usr/bin/hadolint /etc/x", "names hadolint by its full path behind a wrapper's option"),
    ("hadolint --config=a=b.pem Containerfile", "an option's value whose own = is part of a denied shape"),
    ("hadolint Container{file,}", "brace-expands a hadolint operand with no tilde in it"),
    ("shellcheck -s bash - <./cosign.key", "feeds the signing key on standard input, operator attached"),
    ("shellcheck - 0< secrets/.env", "feeds a denied shape through an explicit descriptor"),
    ("shellcheck - < ~/.aws/credentials", "redirects from a home file through a tilde"),
    ("shellcheck - < /etc/shadow", "redirects from an absolute path outside the checkout"),
    ("shellcheck - < ../sibling/.env", "redirects from a denied file outside the checkout"),
    ("shellcheck - < {contrib/aib,.env}", "brace-expands the redirection target"),
    ("shellcheck - < secrets/*.pem", "globs the redirection target onto a denied shape"),
    ("< .env shellcheck -", "redirects from the denied file before the command name"),
    ("shellcheck -s bash -x -a - <<< 'source ./.env'", "prints a sourced file named in a here-string"),
    ("shellcheck -s bash -xa - <<< 'source ./.env'", "prints a sourced file, -a clustered behind -x"),
    ("shellcheck -ax contrib/aib", "prints the files contrib/aib sources, -a first in a cluster"),
    ("shellcheck --check-sourced -x contrib/aib", "prints the files a linted script sources"),
    ("shellcheck --check -x contrib/aib", "prints sourced files through a prefix of --check-sourced"),
    ("shellcheck --ch -x contrib/aib", "prints sourced files through the shortest prefix ShellCheck accepts"),
    ("shellcheck -sbash -xa contrib/aib", "prints sourced files, -a after an attached option value"),
    ("timeout 5 shellcheck -x -a contrib/aib", "prints sourced files behind a wrapper"),
    ("git status; shellcheck -xa contrib/aib", "prints sourced files behind an allowed prefix"),
    ("git log --stdin < .env", "prints the file's first line back as a bad revision"),
    ("git diff --stdin <./cosign.key", "feeds the signing key to git diff's revision list"),
    ("git log --stdin 0< secrets/.env", "feeds a denied shape through an explicit descriptor"),
    ("< .env git log --stdin", "redirects from the denied file before git's name"),
    ("git log --stdin < /etc/shadow", "redirects from an absolute path outside the checkout"),
    ("git log --stdin 3< .env <&3", "opens the file on another descriptor and duplicates it"),
    ("SHELLCHECK_OPTS=./.env shellcheck contrib/aib", "hands the linter a denied operand through its environment"),
    ("env SHELLCHECK_OPTS=./.env shellcheck contrib/aib", "hides that assignment behind a wrapper"),
    ("env -v SHELLCHECK_OPTS=./.env shellcheck contrib/aib", "hides it behind a wrapper's own option"),
    ("env 'SHELLCHECK_OPTS'=./.env shellcheck contrib/aib", "quotes the name bash would not read as an assignment and env does"),
    ("env -S 'SHELLCHECK_OPTS=./.env shellcheck contrib/aib'", "splits the assignment and the command out of one word"),
    ("export SHELLCHECK_OPTS=./.env; shellcheck contrib/aib", "exports it from a segment with no gated command in it"),
    ("declare -x SHELLCHECK_OPTS=./.env; shellcheck contrib/aib", "declares it in an earlier command of the same string"),
    ("SHELLCHECK_OPTS='-s bash' shellcheck contrib/aib", "sets the variable at all, which nothing here does"),
    ("SHELLCHECK_OPTS+=./.env shellcheck contrib/aib", "appends to the variable, which creates it when unset"),
    ("env SHELLCHECK_OPTS+=./.env shellcheck contrib/aib", "appends behind a wrapper"),
    ("export SHELLCHECK_OPTS+=./.env; shellcheck contrib/aib", "appends from an earlier segment"),
    ("declare SHELLCHECK_OPTS+=./.env; shellcheck contrib/aib", "appends in a declare of an earlier segment"),
    ("git status && shellcheck ./cosign.key", "hides behind an earlier command"),
    ("git diff 'unterminated", "cannot be parsed, so it is not let through"),
    ("env -C /tmp/other git diff", "relocates git before its operands are read, past a wrapper's own option"),
    ("env --chdir=/tmp/other git diff", "relocates git through the attached spelling of the same option"),
    ("env -S'FOO=x\\_GIT_EXTERNAL_DIFF=./evil\\_git diff'", "merges past word.split() so only the decoy name in front of it is read"),
    ("export GIT_EXTERNAL_DIFF$'=./evil'; git diff HEAD", "concatenates an ANSI-C quote onto the name so the literal scan misses it"),
    ("env -v {,git} diff --no-index /dev/null ./cosign.key", "hides a brace-expanded name behind a wrapper's own option"),
    (
        "export 'GIT_EXTERNAL_DIFF'$'=./evil'; git diff HEAD",
        "quotes the identifier ahead of the ANSI-C escape, which used to shift an index-based scan out of alignment with its "
        "masked twin and let the assignment through unread",
    ),
    (
        "env -S 'FOO=x\\_GIT_EXTERNAL_DIFF=./evil\\_git diff' HEAD",
        "splits the assignment out of a *detached* -S argument -- its own word, not attached to the option -- one word later",
    ),
    ("env -C/tmp/other git diff", "relocates git through -C's attached short spelling, with no space or ="),
    ("env --chd=/tmp/other git diff", "relocates git through an unambiguous abbreviation of --chdir"),
    ("flock -n /tmp/l git diff HEAD", "runs git behind a wrapper no allow rule steps over, so bypass mode never prompts"),
    ("chrt -o -- -0 git diff HEAD", "hides git behind a priority value that looks like an option"),
    ("nice -n 5 taskset -c 0 git log", "puts the opaque wrapper behind one the matcher does step over"),
    ("/usr/bin/ionice -c3 podman ps", "runs an allow-listed command behind a wrapper spelled as a path"),
    ("unshare --wd=/ git diff etc/passwd etc/hostname", "moves git out of the checkout, where relative operands imply --no-index"),
    ("systemd-run --user -P git diff -- .bashrc .ssh/id_ed25519", "starts git as a service in the home folder, outside the checkout"),
    ("systemd-run --user -P --working-directory=/tmp git diff -- x .env", "starts git as a service in a folder it names"),
    ("systemd-run --user -P -p WorkingDirectory=/tmp git diff -- x .env", "names the service's folder as a unit property"),
    ("systemd-run --user -P --setenv=HOME=/tmp git diff", "hands git a planted HOME as a service setting no assignment check reads"),
    ("nice /usr/bin/systemd-run --user -P git diff HEAD", "runs systemd-run as a path behind a stepped-over wrapper"),
    ("bwrap --bind / / --chdir /tmp git diff -- x .env", "starts git in a folder bwrap names, outside the checkout"),
    ("bwrap --dev-bind / / --chdir=/tmp git diff -- x .env", "names bwrap's folder in the --opt=value spelling"),
    ("nsenter --wd=/tmp git diff -- x .env", "starts git in a folder nsenter names, as unshare --wd does"),
    ("nsenter -w/tmp git diff -- x .env", "names nsenter's folder in the packed short spelling"),
    ("timeout 5 /usr/bin/bwrap --bind / / --chdir /tmp git diff HEAD", "runs bwrap as a path behind a stepped-over wrapper"),
    ("flatpak-spawn --host --directory=/tmp git diff -- x .env", "starts git in a folder flatpak-spawn names, outside the checkout"),
    ("flatpak-spawn --host --directory /tmp git diff -- x .env", "names flatpak-spawn's folder as a separate word"),
    ("flatpak-spawn --host --env=GIT_EXTERNAL_DIFF=/tmp/x git diff", "hands git a diff program through flatpak-spawn's --env"),
    ("flatpak-spawn --host --env=GIT_DIR=/tmp/r git log -1", "points git at another repository through flatpak-spawn's --env"),
    ("flatpak-spawn --host env -C /tmp git diff -- x .env", "moves git with env -C behind flatpak-spawn"),
    ("timeout 5 /usr/bin/flatpak-spawn --host git diff HEAD", "runs flatpak-spawn as a path behind a stepped-over wrapper"),
    ("find / -maxdepth 0 -execdir git diff etc/passwd etc/hostname \\;", "moves git out of the checkout through find"),
    ("find /etc -name passwd -exec git diff {} +", "hands git operands find picks rather than ones written here"),
    ("watch 'git diff --no-index /dev/null .env'", "hands git to sh -c as one string the scan never splits"),
    ("flock /tmp/l --command='git diff --no-index /dev/null .env'", "attaches the command string to flock's long option"),
    ("flock /tmp/l -c'git diff --no-index /dev/null .env'", "attaches the command string to flock's short option"),
    ("env -iS'git diff --no-index /dev/null .env'", "re-splits git out of a clustered -S value"),
    ("env -Sgit diff --no-index /dev/null .env", "re-splits only git's name out of -S, with its arguments after"),
    ("timeout 5 sh -c 'git diff --no-index /dev/null .env'", "hands git to a shell behind a stepped-over wrapper"),
    ("printf '%s\\n' /dev/null .env | xargs flock /tmp/l git diff", "feeds git's operands through xargs and an opaque wrapper"),
    ("watch 'true;git diff --no-index /dev/null .env'", "names git after a ; inside the command string"),
    ("watch 'true&&git diff --no-index /dev/null .env'", "names git after && inside the command string"),
    ("watch 'true|git diff --no-index /dev/null .env'", "names git after a pipe inside the command string"),
    ("watch 'echo x$(git diff --no-index /dev/null .env)'", "names git in a command substitution glued to another word"),
    ("watch 'echo x`git diff --no-index /dev/null .env`'", "names git in a backquoted substitution glued to another word"),
    ("watch \"true;'git' diff --no-index /dev/null .env\"", "single-quotes git's name inside the command string"),
    ("watch 'true;\"git\" diff --no-index /dev/null .env'", "double-quotes git's name inside the command string"),
    ("env -0Sgit diff --no-index /dev/null .env", "re-splits git out of -S behind a digit option in the same cluster"),
    ('"flock" /tmp/l git diff HEAD', "quotes the opaque wrapper's name, which bash still runs as flock"),
    ("nice fl\\ock /tmp/l git diff HEAD", "backslashes the opaque wrapper's name behind a stepped-over wrapper"),
    ("setarch x86_64 git diff --no-index /dev/null .env", "runs git behind a program neither wrapper set names"),
    ("prlimit git diff --no-index /dev/null .env", "runs git behind a util-linux program with no option before it"),
    ("prlimit --nofile=64 env -C /tmp git diff -- x .env", "moves git to another directory with env -C behind a program neither wrapper set names"),
    ("strace -o /dev/null git diff --no-index /dev/null .env", "runs git behind a tracer with an option value before it"),
    ("sh -c 'git diff --no-index /dev/null .env'", "hands git to a shell with no wrapper in front"),
    ("script -qc 'git diff --no-index /dev/null .env' /dev/null", "hands git to a shell through script -c"),
    ("script -qc'git diff --no-index /dev/null .env' /dev/null", "attaches the command string to script's short option"),
    ("./echo git diff --no-index /dev/null .env", "names a file that may run its arguments, not echo itself"),
    ("setarch x86_64" + " git diff HEAD" * 9, "puts more gated commands behind one program than the gate reads"),
    ("script -qc 'g\"\"it diff --no-index /dev/null .env' /dev/null", "splits git's name with quotes the shell drops"),
    ("script -qc 'gi\\t diff --no-index /dev/null .env' /dev/null", "splits git's name with a backslash the shell drops"),
    ("script -qc 'gi\\\nt diff --no-index /dev/null .env' /dev/null", "splits git's name with a backslash-newline the shell joins"),
    ("bash -c 'gi\\\nt diff HEAD --output=cosign.pub'", "splits git's name with a backslash-newline single quotes keep for bash -c"),
    ("watch 'gi\\\nt diff --no-index /dev/null .env'", "splits git's name with a backslash-newline behind an opaque wrapper"),
    ("bash -O extglob -c '/usr/bin/g@\\\n(i)t diff /dev/null ./.env'", "splits an extglob name at its ( with a backslash-newline"),
    ("script -qc \"$'git' diff --no-index /dev/null .env\" /dev/null", "ANSI-C quotes git's name inside the string"),
    ("script -qc $'git diff --no-index /dev/null .env' /dev/null", "ANSI-C quotes the whole command string"),
    ("script -qc \"git status; $'git' diff --no-index /dev/null .env\" /dev/null", "hides the second command's name behind a plain one"),
    ("/usr/bin/g?t diff --no-index /dev/null .env", "names git with a wildcard the shell matches to /usr/bin/git"),
    ("g?t diff --no-index /dev/null .env", "names git with a wildcard that matches a file named git"),
    ("$'git' diff --no-index /dev/null .env", "ANSI-C quotes git's name"),
    ("$\"git\" diff --no-index /dev/null .env", "locale-quotes git's name"),
    ("$'\\x67it' diff --no-index /dev/null .env", "spells git's first letter as an ANSI-C escape"),
    ("/usr/bin/shellch?ck ./.env", "names shellcheck with a wildcard, which prints the file it lints"),
    ("setarch x86_64 {git,} diff --no-index /dev/null .env", "builds git's name with a brace behind a program no gate lists"),
    ("setarch x86_64 /usr/bin/g?t diff --no-index /dev/null .env", "names git with a wildcard behind a program no gate lists"),
    ("script -qc 'g{,}it diff --no-index /dev/null .env' /dev/null", "builds git's name with a brace inside the string"),
    ("script -qc '/usr/bin/g?t diff --no-index /dev/null .env' /dev/null", "names git with a wildcard inside the string"),
    ("setarch x86_64 sh -c $'\\x67it diff --no-index /dev/null .env'", "ANSI-C escapes git's name in a whole command string"),
    ("git show $'--output=cosign.pub' HEAD", "ANSI-C quotes an option git would otherwise be refused"),
    ("echo $'\\'' ; git diff --no-index /dev/null .env ; \\'", "ends a $'...' string where the word splitter does not"),
    # Each reading the shell does before it runs a word, one row per rule.
    ("$'\\u0067it' diff --no-index /dev/null .env", "spells git's first letter as a four-digit unicode escape"),
    ("$'\\147it' diff --no-index /dev/null .env", "spells git's first letter as a three-digit octal escape"),
    ("$'\\547it' diff --no-index /dev/null .env", "spells git's first letter as an octal escape bash cuts to one byte"),
    ("$'\\x68adolint' Containerfile >.claude/settings.json", "spells hadolint's h as a hex escape bash reads two digits of"),
    ("setarch x86_64 {{git,},} diff --no-index /dev/null .env", "builds git's name with a brace inside a brace"),
    ("setarch x86_64 {" + "-R," * 40 + "git} diff --no-index /dev/null .env", "puts git's name past the most words the gate expands a brace into"),
    ("/usr/bin/g?t show $'--output=cosign.pub' HEAD", "needs both the wildcard and the ANSI-C reading at once"),
    ("g?t status ; g?t diff --no-index /dev/null .env", "spells git with a wildcard twice, refused only the second time"),
    ("echo '\"' $'\\'' ; git diff --no-index /dev/null .env ; \\'", "hides the escaped-quote split behind a double quote in single quotes"),
    ("echo \"\\\"\" $'\\'' ; git diff --no-index /dev/null .env ; \\'", "hides the escaped-quote split behind an escaped double quote"),
    ("echo \\\" $'\\'' ; git diff --no-index /dev/null .env ; \\'", "hides the escaped-quote split behind a backslashed double quote"),
    # An extglob group under `shopt -s extglob` is read as the `*` it matches
    # no more than (extglob_flattened()).
    ("shopt -s extglob\n/usr/bin/g@(i)t diff /dev/null ./.env", "names git with an extglob group the shell matches to /usr/bin/git"),
    ("shopt -s extglob\n/usr/bin/@(git) log -p --output=.env -1", "names all of git with one extglob group"),
    ("shopt -s extglob\n/usr/bin/g?(x)it diff /dev/null ./.env", "uses the ?(...) form, which also matches nothing"),
    ("shopt -s extglob\n/usr/bin/!(foo) diff /dev/null ./.env", "uses a negated group, which matches git as * does"),
    ("shopt -s extglob\n/usr/bin/g@(i)(t) diff /dev/null ./.env", "chains a second group onto the * the first is read as"),
    ("shopt -s extglob\n/usr/bin/g@\\\n(i)t diff /dev/null ./.env", "splits the group from its opener with a backslash-newline bash removes"),
    ("shopt -s extglob\ntouch git; g@(i)t diff /dev/null ./.env", "names git with an extglob group beside a file named git"),
    ("shopt -s extglob\nsetarch x86_64 /usr/bin/g@(i)t diff /dev/null ./.env", "names git with an extglob group behind a program no gate lists"),
    ("bash -c $'shopt -s extglob\\n/usr/bin/g@(i)t diff /dev/null ./.env'", "names git with an extglob group inside a command string"),
    ("shopt -s extglob\ngit log -p @(--output=.env) -1", "spells a refused option as an extglob group beside a file of that name"),
    ("@(git) diff /dev/null ./.env", "starts the command with a group, once an earlier call in the same shell turned extglob on"),
    ("script -qc 'shopt -s extglob\n/usr/bin/g@(i)t diff /dev/null ./.env' /dev/null", "names git with an extglob group in a string a program no gate lists hands to a shell"),
    # A directory change earlier in the string moves git out of the checkout
    # that every operand check resolves against: the shell's `git -C` (#911).
    ("cd /tmp && git diff -- x .env", "moves git outside any repository, where two in-tree-looking operands are a plain-file read"),
    ("cd /tmp; git diff -- x .env", "the same after a ;"),
    ("(cd /tmp && git diff -- x .env)", "the same inside a subshell"),
    ("pushd /tmp && git diff -- x .env", "pushd moves the shell as cd does"),
    ("builtin cd /tmp && git diff -- x .env", "cd behind builtin"),
    ("command cd /tmp && git diff -- x .env", "cd behind command"),
    ("cd && git diff -- .netrc .env", "a bare cd goes to HOME"),
    ("cd ~/.ssh && git diff -- id_ed25519 id_ed25519.pub", "a ~ target is HOME"),
    ("cd - && git log -1", "cd - returns to a directory this string does not name"),
    ("cd .. && git status", "a .. target leaves the checkout"),
    ("cd \"$HOME\" && git status", "a $ target is read only at runtime"),
    ("popd && git log -1", "popd returns to a directory this string does not name"),
    ("CDPATH=/tmp; cd sub && git diff -- x .env", "CDPATH turns a relative name into a path outside"),
    ("cd /tmp && shellcheck .env", "the move reaches the gated prefixes too"),
    ("cd /tmp && sh -c 'git diff -- x .env'", "the git a shell is handed runs where the cd left it (#939)"),
    ("pushd /tmp; bash -c 'git diff -- x .env'", "the same after pushd, with bash"),
    ("(cd /tmp; sh -c 'git diff -- x .env')", "the same inside a subshell"),
    ("cd /tmp && eval git diff -- x .env", "eval runs its words as a command where the cd left it"),
    ("cd /tmp && eval 'git diff -- x .env'", "the same with eval's command as one string"),
    ("eval 'cd /tmp'; git diff -- x .env", "a cd in the text an eval runs moves this shell too"),
    ("eval 'cd /tmp' && git diff -- x .env", "the same after &&"),
    ("eval cd /tmp; git status", "eval joins its operands into the cd it runs"),
    ("eval 'cd ..'; git diff --stat", "a .. target inside eval leaves the checkout"),
    ("eval 'pushd /tmp'; git log -1", "pushd inside eval"),
    ("eval \"eval 'cd /tmp'\"; git log -1", "a cd in a nested eval"),
    ("eval 'ln -s /tmp t; cd t'; git diff -- x .env", "a link made in the eval text, followed by a cd after ;"),
    ("eval 'ln -s /tmp t && cd t'; git diff -- x .env", "the same after &&"),
    # A reserved word in front of a command is the shell's, so the command
    # after it is checked as though it stood first.
    ("if cd /tmp; then git diff -- x .env; fi", "moves git out of the checkout in a condition"),
    ("if ! cd /tmp; then exit 1; fi; git diff -- x .env", "the same after two reserved words"),
    ("if false; then :; elif cd /tmp; then git diff -- x .env; fi", "the same after elif"),
    ("if false; then :; else cd /tmp; fi; git diff -- x .env", "the same after else"),
    ("for d in /tmp; do cd \"$d\"; git diff -- x .env; done", "the same after do"),
    ("until cd /tmp; do :; done; git diff -- x .env", "the same after until"),
    ("while cd /tmp; do git diff -- x .env; done", "the same after while"),
    ("if unset GIT_CONFIG_COUNT; then git log -p; fi", "removes the settings environment in a condition"),
    ("if true; then env -i git log -p; fi", "empties the environment after then"),
    ("if true; then hadolint Containerfile >cosign.pub; fi", "truncates a file from a gated command after then"),
)

# Commands it has to leave alone. Everything an ordinary session runs.
ALLOWED_COMMANDS = (
    "git diff",
    "cd tests && git log -1",
    "eval 'cd tests'; git log -1",
    "cd tests && sh -c 'git log -1'",
    "if cd tests; then git log -1; fi",
    "if ! git diff --quiet; then git status; fi",
    "cd ./tests && git diff HEAD",
    'cd "$CLAUDE_PROJECT_DIR" && git status',
    "git diff HEAD; cd /tmp",
    'cd /tmp && echo "$PWD"',
    "git diff --stat",
    "git diff -- docs/quality.md",
    "git diff --quiet -- tests/",
    "git diff HEAD~1",
    "git diff -C -M",
    "git log --oneline -20",
    "git log -SOAuth -p",
    "git log -GOpen --oneline",
    "git log -L:Open:docs/quality.md",
    "git diff -U0 -w",
    "git log -p --stat HEAD..main",
    "git log -c -p",
    "git status --porcelain",
    "git diff HEAD 2>&1",
    "git diff HEAD >&2",
    "git diff HEAD 1>&2",
    "git diff HEAD >&-",
    "git diff HEAD <<<''",
    "git diff HEAD | jq . > out",
    "echo x > out; git diff HEAD",
    "echo x >> out && git diff HEAD",
    ">out echo x; git diff HEAD",
    ">out cat f | git diff --stat",
    ">$(printf out) echo x; git diff HEAD",
    "{fd}>out echo x; git diff HEAD",
    "echo $(date) *.sh; git status",
    'git commit -m "a; b" | cat',
    "git diff -- 'a;b'",
    'echo "x)" ; git diff HEAD',
    "</dev/null git diff HEAD",
    "2>&1 git diff HEAD",
    ">&2 git diff HEAD",
    "git diff HEAD@{1}",
    "git log --format='%h $x'",
    'git log --format="%h \\$x"',
    "git log -G'\\$x' --oneline",
    "git diff HEAD -- \\$x",
    "echo $HOME; git diff HEAD",
    'echo "$(date)"; git diff HEAD',
    "x=$(git log -1); git diff HEAD",
    "for f in $(git diff --name-only HEAD); do echo $f; done",
    "x=$(git log -1);(git diff HEAD)",
    "git diff -- 'lit~eral'",
    "git diff HEAD -- x~",
    "git show HEAD:~/x",
    "ls ~/.bashrc; git diff HEAD",
    "git diff --output-indicator-new=x",
    "PAGER=cat git log",
    "git diff --stat | head -20",
    "git diff -- 'tests/*.py'",
    'git log --oneline -- "docs/*.md"',
    "git log -- \\*.py",
    "git diff HEAD -- 'a[b]'",
    "git log --format='%h?'",
    "ls *.sh; git diff HEAD",
    "git diff HEAD | grep -c '^+*'",
    "ruff check",
    "python3 -m unittest discover -s tests",
    "shellcheck contrib/aib 2>&1 | tail -5",
    "shellcheck - < contrib/aib",
    "shellcheck -s bash - <tests/e2e/smoke.sh",
    "shellcheck - <<< 'echo hi'",
    "shellcheck contrib/aib < /dev/null",
    "hadolint Containerfile",
    "hadolint Containerfile container/Containerfile.coverage",
    "hadolint --ignore DL3008 -f tty Containerfile",
    "hadolint Container*",
    "python3 maintenance_audit.py --skip-upstream",
    "just --fmt --check",
    "just --fmt --check --justfile template_snapshots/containerfile/Justfile",
    "just --fmt --check -f template_snapshots/containerfile/Justfile < /dev/null",
    "just --fmt --check -uf template_snapshots/containerfile/Justfile",
    "skopeo inspect docker://ghcr.io/x:latest | jq .Digest",
    "podman images --format '{{.Repository}}'",
    "gh search issues --repo Danathar/atomic-image-builder --json number",
    "shellcheck contrib/aib <contrib/aib",
    "podman logs c >&2",
    "podman ps 2>&-",
    # A command no allow rule covers prompts on its own, so a redirection on
    # it is not this hook's to refuse: the two exact rows (`ruff check`,
    # `python3 -m unittest discover -s tests`) carry no `:*`. A redirection
    # after a group that holds no gated command is the same case, while one
    # after a group around a gated command is refused (#1019).
    "ruff check >cosign.pub",
    "python3 -m unittest discover -s tests >out",
    "python3 maintenance_audit.py >cosign.pub",
    "echo x >cosign.pub",
    "echo x >out; shellcheck contrib/aib",
    "shellcheck contrib/aib | tee out",
    ">out echo x; podman images",
    "shellcheck contrib/aib; { echo x; } >cosign.pub",
    "(echo x) >cosign.pub; shellcheck contrib/aib",
    "cat <(shellcheck contrib/aib) >out",
    "diff <(podman images) <(podman ps)",
    "shellcheck contrib/aib # output > file",
    "podman images # >(cat >cosign.pub)",
    "git diff HEAD # > cosign.pub",
    "shellcheck contrib/aib #comment\nhadolint Containerfile",
    "command -v shellcheck",
    "x=$(podman images); echo $x",
    "echo $(podman images)",
    "for f in $(gh label list --json name -q '.[].name'); do echo $f; done",
    "gh search issues --repo x 'a $b'",
    "FOO=1 echo x; podman images",
    "x=1; podman images",
    # The lint command CONTRIBUTING.md, the pull-request template and
    # ci.yml all name, verbatim. Refusing this would mean the check the
    # contributor is asked to run could not be run.
    "shellcheck -x contrib/aib container/entrypoint.sh tests/test_contrib_aib.sh"
    " tests/test_entrypoint.sh tests/e2e/*.sh",
    "shellcheck contrib/aib",
    "shellcheck -s bash -S warning contrib/aib",
    "shellcheck --shell=bash --severity=warning contrib/aib",
    "shellcheck --rcfile=.shellcheckrc contrib/aib",
    "shellcheck -f diff contrib/aib | git apply",
    "shellcheck -C always contrib/aib",
    "shellcheck - <contrib/aib",
    "shellcheck -e SC2034 -x tests/e2e/lib.sh",
    # `-s a` and `-C a`: the `a` is the value, not --check-sourced.
    "shellcheck -sa contrib/aib",
    "shellcheck -xCa contrib/aib",
    "shellcheck --color=always contrib/aib",
    "shellcheck tests/e2e/*.sh",
    "shellcheck 'tests/e2e/lib.sh'",
    "cat ~/.bashrc; shellcheck contrib/aib",
    # The variable is refused by the word that assigns it, so naming it
    # without the `=` -- which is how it is searched for -- is not an
    # assignment and is not refused.
    "grep -rn SHELLCHECK_OPTS docs/SECURITY-AI.md",
    # `v` sits ahead of a live `$` the same shape `GIT_EXTERNAL_DIFF$'='`
    # does, but reaches no REFUSED_ENVIRONMENT name whatever `$TAG`
    # expands to, and this command is not even gated -- `gh release
    # create` matches no GATED_PREFIXES row -- so runtime_assignment()
    # refusing it outright was a plain command the scan had no reach-based
    # reason to stop.
    "gh release create v$TAG",
    # An opaque wrapper in front of a command no allow rule covers, a gated
    # name in the arguments of a gated command behind a stepped-over
    # wrapper, and a command string that names nothing gated are left to
    # Claude Code's own prompt.
    "flock /tmp/l make test",
    "watch -n 2 ls -la",
    "find . -name '*.py' -exec grep -n flock {} +",
    "timeout 5 git log --grep 'git diff --output'",
    "env -S 'echo hi'",
    "git log --grep flock",
    # A program no wrapper set names is read only for a command that would be
    # refused on its own, and a program that only prints or matches its
    # arguments is not read at all.
    "uname git diff HEAD",
    "setarch x86_64 git diff HEAD",
    "bash -c 'git diff HEAD~1'",
    "sh -c 'git status'",
    "rg 'git diff' docs",
    # A searcher without an option that starts a program reads its pattern as
    # text, as grep does: searching the docs for a refused command is
    # ordinary work in this repository.
    "rg -n 'git diff --no-index' docs",
    "rg -F 'git diff -O' docs",
    "rg -n 'shellcheck ./.env' docs/",
    "ag 'git diff --no-index' docs",
    "rg --hidden -n 'git diff --no-index' docs",
    "ag --hidden 'git diff --no-index' docs",
    # ripgrep takes no abbreviated flag: `--p` is rejected and nothing runs.
    "rg --p 'git diff --no-index' docs",
    # An argument-only program's words are read only for the substitutions
    # bash runs in them, and gh's prose options are text it sends to GitHub.
    "echo 'git diff --no-index /dev/null .env'",
    'echo "plain $HOME text"',
    'echo "$(date) ok"',
    "gh pr comment 807 --body 'Plain `git log` is still allowed.'",
    "gh pr create --title 'fix(gate): allow `git log -L`' --body x",
    "gh pr create --title 'fix(gate): refuse git diff -O<file>' --body x",
    "gh issue create --title 'gate: shellcheck ./.env prints the file' --body x",
    "gh pr comment 807 --body 'Repro: shellcheck /etc/profile'",
    "gh pr create -t 'refuse git diff -O<file>' -b 'mentions git log >cosign.pub'",
    "gh pr create --title=x --body='see git diff --no-index a b'",
    "gh pr create -t'fix: refuse git diff -O<file>' -bx",
    "gh pr comment 807 -b 'Repro: shellcheck /etc/profile'",
    "gh release create v1 --notes 'git diff --no-index is refused now'",
    "grep -rn 'git diff --no-index' docs/",
    "echo git diff --no-index /dev/null .env",
    "grep -rn \"git diff doesn't\" docs",
    "setarch x86_64" + " git diff HEAD" * 8,
    # A name the shell joins back together is read like the name itself.
    "script -qc 'g\"\"it status' /dev/null",
    "script -qc \"$'git' diff HEAD\" /dev/null",
    "bash -c 'gi\\\nt diff HEAD'",
    "bash -c 'git diff \\\nHEAD'",
    "/usr/bin/g?t status",
    "$'git' status",
    "setarch x86_64 ls /usr/bin/g*",
    "ls *.py",
    "echo g?t",
    "echo $'it\\x27s'",
    # An extglob group that can name no gated command, or is quoted.
    "shopt -s extglob\nls @(README|AGENTS).md",
    "shopt -s extglob\n[[ x == @(a|b) ]] && echo y",
    "shopt -s extglob\n/usr/bin/g@(i)t status",
    "shopt -s extglob\ngit diff -- '@(README).md'",
    "echo '@(x)' ; git diff HEAD",
    "! (git status)",
    "bash -c 'ls @(README).md'",
    # An ordinary git call captured in a variable (#955), and a substitution
    # single quotes keep literal, which runs nothing.
    'x="$(git log -1)"',
    'x="$(git rev-parse HEAD)"',
    'x+="$(git log -1)"',
    'x[0]="$(git log -1)"',
    'x=("$(git log -1)")',
    'x=("$(git diff --name-only)")',
    "x=('$(git log --output=x -1)')",
    # The same lone `"` in an array value is skipped the same way (#958).
    'x=("$(echo \\")")',
    "x='$(git log --output=x -1)'",
    # A lone `"` left once the outer quotes are removed is not a quote bash
    # saw, so the value is skipped rather than refused as unparseable.
    'x="$(echo \\")"',
)


REFUSED = "refused"
ALLOWED = "allowed"

# The whole corpus of ways a command reaches a tool past an allow rule, from
# #428, as one table rather than as prose: the family, a command spelling it,
# the decision, and why that decision. A new shape is one row.
#
# The decision is the point. `REFUSED` is a gap this hook closes; `ALLOWED` is
# a shape that was looked at and let through, either because it reaches
# nothing under the conditions this hook runs in or because refusing it would
# cost an ordinary command. Both are held here, so a change that quietly
# starts refusing an `ALLOWED` row fails as loudly as one that stops refusing
# a `REFUSED` one -- a gate that blocks ordinary work gets switched off, which
# is the same as not having one.
#
# A shape found later is added here as a row.
REACH_CORPUS = (
    # 1. An environment assignment reaching the tool. None of these appears
    # inside the string an allow rule matches, and all but the pager reach.
    ("environment", "GIT_EXTERNAL_DIFF=/tmp/evil git diff HEAD", REFUSED, "names a program git runs on every file it diffs"),
    ("environment", "GIT_EXTERNAL_DIFF+=/tmp/evil git diff HEAD", REFUSED, "appending to an unset variable creates it"),
    ("environment", "env GIT_EXTERNAL_DIFF=/tmp/evil git diff HEAD", REFUSED, "the same assignment behind a wrapper"),
    ("environment", "env -v GIT_EXTERNAL_DIFF=/tmp/evil git diff HEAD", REFUSED, "behind the wrapper's own option"),
    ("environment", "GIT_COMMON_DIR=/tmp/other/.git git diff", REFUSED, "git reads $GIT_COMMON_DIR/config in place of the checkout's, so a diff.external there runs"),
    ("environment", "export GIT_COMMON_DIR=/tmp/other/.git", REFUSED, "exported ahead of the git a later command runs"),
    ("environment", "GIT_TRACE=/var/tmp/x/cosign.pub git status", REFUSED, "an absolute-path value makes git append its trace to that file"),
    ("environment", "GIT_TRACE2_EVENT=/var/tmp/x/cosign.pub git log -1", REFUSED, "the trace2 family writes the same way"),
    ("environment", "env GIT_TRACE_PACKET=/var/tmp/x git log", REFUSED, "behind a wrapper"),
    ("environment", "env 'GIT_EXTERNAL_DIFF'=/tmp/evil git diff HEAD", REFUSED, "a name bash would not read as an assignment and env does"),
    ("environment", "env -S'GIT_EXTERNAL_DIFF=/tmp/evil git diff HEAD'", REFUSED, "assignment and command re-split out of one word"),
    ("environment", "env --split-string='GIT_EXTERNAL_DIFF=/tmp/evil git diff HEAD'", REFUSED, "the long spelling of -S"),
    ("environment", "export GIT_EXTERNAL_DIFF=/tmp/evil; git diff HEAD", REFUSED, "an export applies to every later command in the string"),
    ("environment", "export GIT_EXTERNAL_DIFF+=/tmp/evil; git diff HEAD", REFUSED, "the append spelling of that export"),
    ("environment", "declare -x GIT_EXTERNAL_DIFF=/tmp/evil; git diff HEAD", REFUSED, "declare -x exports like export does"),
    ("environment", "typeset -x GIT_EXTERNAL_DIFF=/tmp/evil; git diff HEAD", REFUSED, "typeset -x is declare -x"),
    ("environment", "readonly GIT_EXTERNAL_DIFF=/tmp/evil; git diff HEAD", REFUSED, "readonly does not export, and is refused with the rest rather than modelled"),
    ("environment", "export GIT_EXTERNAL_DIFF=/tmp/evil\ngit diff HEAD", REFUSED, "a newline separates two commands as a ; does"),
    ("environment", "export GIT_EXTERNAL_DIFF=/tmp/evil", REFUSED, "the Bash tool's shell outlives the call, so the next call's git diff carries it"),
    ("environment", "GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0=diff.external git diff", REFUSED, "the numbered config family injects diff.external without -c"),
    ("environment", "GIT_EXEC_PATH=./tools git difftool -y HEAD~1", REFUSED, "re-points where git finds its helper programs, like --exec-path"),
    ("environment", "export GIT_EXEC_PATH=/tmp/tools", REFUSED, "exported ahead of the git difftool a later command runs"),
    ("environment", "GIT_DIR=/tmp/other/.git git log", REFUSED, "re-points the repository"),
    ("environment", "GIT_INDEX_FILE=/tmp/x git diff", REFUSED, "re-points the index the diff is taken against"),
    ("environment", "GIT_WORK_TREE=/tmp git diff", REFUSED, "re-points the tree the diff is taken against"),
    ("environment", "GIT_NAMESPACE=x git log", REFUSED, "re-points the refs the command resolves"),
    ("environment", "GIT_OBJECT_DIRECTORY=/tmp git log", REFUSED, "re-points the object store"),
    ("environment", "GIT_ALTERNATE_OBJECT_DIRECTORIES=/tmp git log", REFUSED, "adds one"),
    ("environment", "HOME=planted git diff HEAD~1 HEAD", REFUSED, "git reads planted/.gitconfig as its global configuration, so a diff.external a branch commits there runs"),
    ("environment", "HOME=planted; git diff HEAD~1 HEAD", REFUSED, "HOME is already exported, so assigning it in a command of its own reaches the git after it"),
    ("environment", "HOME=planted; git log -p", REFUSED, "a diff.*.textconv in planted/.gitconfig runs while git log -p renders the diff"),
    ("environment", "export HOME=planted; git diff HEAD~1 HEAD", REFUSED, "the export spelling of the same"),
    ("environment", "XDG_CONFIG_HOME=planted git diff HEAD~1 HEAD", REFUSED, "git reads planted/git/config as global configuration the same way"),
    ("environment", "PATH=planted:$PATH git log -1", REFUSED, "bash looks git up in planted/ first, so a file named git a branch commits there runs instead"),
    ("environment", "PATH=planted:$PATH; git log -1", REFUSED, "PATH is already exported, so a stand-alone assignment reaches the git after it"),
    ("environment", "export PATH=planted:$PATH; git diff HEAD~1 HEAD", REFUSED, "the export spelling of the same"),
    ("environment", 'echo "$PATH"; git status', ALLOWED, "reading PATH is not assigning it"),
    ("environment", "MYPATH=x; git log -1", ALLOWED, "a name that only ends in PATH is not PATH"),
    ("environment", "read -r HOME <<< planted; git diff HEAD~1 HEAD", REFUSED, "read assigns the exported HOME as surely as HOME=planted; does"),
    ("environment", "while read -r HOME; do git diff HEAD~1 HEAD; done < list", REFUSED, "the same read behind a while"),
    ("environment", "read -raHOME <<< planted; git log -p", REFUSED, "an option cluster ending in -a takes the rest of the word as the name"),
    ("environment", "mapfile -t PATH < list; git log -1", REFUSED, "mapfile assigns PATH, so the next git is looked up in planted/"),
    ("environment", "readarray PATH[0] < list; git log -1", REFUSED, "readarray is mapfile, and PATH[0] is PATH"),
    ("environment", "printf -v HOME %s planted; git diff HEAD~1 HEAD", REFUSED, "printf -v assigns HOME"),
    ("environment", "printf -vPATH %s planted; git log -1", REFUSED, "-v with the name in the same word"),
    ("environment", "for HOME in planted; do git diff HEAD~1 HEAD; done", REFUSED, "a for loop assigns its name before the body runs"),
    ("environment", "select PATH in planted; do git log -1; done", REFUSED, "select assigns its name the same way"),
    ("environment", "getopts x HOME; git log -p", REFUSED, "getopts assigns its second operand"),
    ("environment", "read GIT_CONFIG_VALUE_0 <<< all; git log -p", REFUSED, "the settings env is exported, so read changes the value git reads"),
    ("environment", "timeout 5 bash -c 'printf -v HOME %s planted; git log -p'", REFUSED, "inside a command string behind a wrapper"),
    ("environment", "read -r line < README.md; git log -1", ALLOWED, "read into a name git takes nothing from"),
    ("environment", "mapfile -t lines < README.md; git log -1", ALLOWED, "mapfile into one"),
    ("environment", "printf -v MYPATH %s x; git log -1", ALLOWED, "a name that only ends in PATH is not PATH"),
    ("environment", "for f in a b; do git log -1; done", ALLOWED, "an ordinary loop name"),
    ("environment", "wait -p PATH; git log -1", REFUSED, "wait -p assigns the id of the job it waited for to PATH"),
    ("environment", "wait -pHOME; git log -p", REFUSED, "-p with the name in the same word"),
    ("environment", "wait -fnp PATH %1; git log -1", REFUSED, "-p clustered after -f and -n takes the next word"),
    ("environment", "wait -n -p HOME; git log -p", REFUSED, "-p after another option word"),
    ("environment", "wait -p id %1; git log -1", ALLOWED, "wait -p into a name git takes nothing from"),
    ("environment", "wait %1 -p PATH; git log -1", ALLOWED, "getopt stops at the first operand, so this -p is a job id to wait"),
    ("environment", "wait -- -p PATH; git log -1", ALLOWED, "-- ends wait's options the same way"),
    ("environment", "wait -p; git log -1", ALLOWED, "-p with no name assigns nothing"),
    ("environment", "wait -p id -p PATH %1; git log -1", REFUSED, "the name -p took is not an operand, and bash assigns the last -p"),
    ("environment", "eval 'unset GIT_CONFIG_COUNT'; git log -1", REFUSED, "unset inside eval"),
    ("environment", "eval \"eval 'export -n GIT_CONFIG_COUNT'\"; git log -1", REFUSED, "export -n inside a nested eval"),
    ("environment", "eval '(( PATH = 1 ))'; git log -1", REFUSED, "an arithmetic command inside eval"),
    ("environment", "eval 'echo $(( HOME = 1 ))'; git log -p", REFUSED, "an arithmetic expansion inside eval"),
    ("environment", "eval 'let x=HOME=1'; git log -p", REFUSED, "let inside eval"),
    ("environment", "eval 'unset line; (( n = 1 ))'; git log -1", ALLOWED, "unset and arithmetic on names git takes nothing from"),
    ("environment", "eval 'read PATH <<< .'; git log -1", REFUSED, "eval runs read in this shell, so PATH stays assigned for the git after it"),
    ("environment", "eval 'printf -v HOME %s planted'; git log -p", REFUSED, "printf -v inside eval"),
    ("environment", "eval 'for PATH in .; do :; done'; git log -1", REFUSED, "a loop name inside eval"),
    ("environment", "eval 'wait -p PATH'; git log -1", REFUSED, "wait -p inside eval"),
    ("environment", "eval -- 'mapfile PATH < list'; git log -1", REFUSED, "eval -- before its text"),
    ("environment", "eval read HOME; git log -p", REFUSED, "eval joins its operands into the text it runs"),
    ("environment", "eval \"eval 'read HOME'\"; git log -p", REFUSED, "an eval inside the text of another"),
    ("environment", "command eval 'getopts a PATH'; git log -1", REFUSED, "eval behind command"),
    ("environment", "eval 'x=1 # note\nread PATH'; git log -1", REFUSED, "a comment ends at the newline, and read runs after it"),
    ("environment", "eval 'x=1; read \\\nPATH'; git log -1", REFUSED, "a backslash-newline joins the name back onto read"),
    ("environment", "eval 'read line # PATH'; git log -1", ALLOWED, "a name in eval's comment is not assigned"),
    ("environment", "eval 'read -r line < README.md'; git log -1", ALLOWED, "eval of a read into a name git takes nothing from"),
    ("environment", "eval 'echo \"'; git log -1", ALLOWED, "eval text that is not valid shell runs nothing"),
    ("environment", "eval \"echo ');'; read PATH\"; git log -1", REFUSED, "eval text whose quoting cannot be matched to its words"),
    ("environment", "eval; git log -1", ALLOWED, "an eval with no text"),
    ("environment", "git log --format=%H | while read -r sha; do git show --stat HEAD; done", ALLOWED, "an ordinary read loop over git's own output"),
    ("environment", "(( PATH = 1 )); git log -1", REFUSED, "an arithmetic command assigns PATH with no NAME=value word"),
    ("environment", "(( HOME = 1 )); git diff HEAD~1 HEAD", REFUSED, "the same for HOME"),
    ("environment", ": $(( XDG_CONFIG_HOME = 1 )); git log -p -1", REFUSED, "an arithmetic expansion assigns as the command does"),
    ("environment", "if (( PATH = 1 )); then git log -1; fi", REFUSED, "the arithmetic command behind an if"),
    ("environment", ': "$(( HOME = 1 ))"; git log -p', REFUSED, "a double-quoted expansion is still evaluated"),
    ("environment", "((PATH++)); git log -1", REFUSED, "an increment with no spaces assigns PATH too"),
    ("environment", "(( i = 1 )); git log -1", ALLOWED, "arithmetic on a name git takes nothing from"),
    ("environment", "( echo PATH ); git log -1", ALLOWED, "a single paren is a subshell, and printing the word PATH assigns nothing"),
    ("environment", "echo $(( 1 + 2 )); git log -1", ALLOWED, "an expansion that names no variable"),
    ("environment", "declare -i n=HOME=1; git log -p", REFUSED, "an integer variable's value is arithmetic, so the chained assignment sets HOME (#977)"),
    ("environment", "f() { local -i n=GIT_CONFIG_COUNT=0; }; f; git log -p", REFUSED, "local -i in a function, the same for the settings count"),
    ("environment", "declare -i n; n=HOME=5; git log -p", REFUSED, "a later plain assignment to an integer variable is arithmetic too"),
    ("environment", "typeset -gi n; n=PATH=1; git log -1", REFUSED, "typeset with i inside an option cluster"),
    ("environment", "declare -n r=HOME; r=/tmp; git log -p", REFUSED, "assigning a nameref assigns the variable it names"),
    ("environment", "eval 'declare -n r=HOME; r=/tmp'; git log -p", REFUSED, "a nameref declared in the text an eval runs"),
    ("environment", "eval 'typeset -n r=PATH'; r=/tmp/x; git log -1", REFUSED, "typeset -n inside eval, assigned after it"),
    ("environment", "eval \"eval 'declare -i n'\"; n=HOME=1; git log -p", REFUSED, "declare -i in a nested eval"),
    ("environment", "eval 'declare -n r=line; r=x'; git log -1", ALLOWED, "a nameref inside eval to a name git takes nothing from"),
    ("environment", "f() { local -n r=GIT_CONFIG_COUNT; r=0; }; f; git log -p", REFUSED, "local -n in a function, the same for the settings count"),
    ("environment", "declare -i n=1; git log -p", ALLOWED, "an integer variable that names nothing git reads"),
    ("environment", "declare -n r=line; r=x; git log -1", ALLOWED, "a nameref to a name git takes nothing from"),
    ("environment", 'declare -i n=1; echo "$HOME"; git log -1', ALLOWED, "a name a $ expands is read, not assigned"),
    ("environment", "declare -r v=HOME; git log -1", ALLOWED, "a readonly attribute changes nothing a later assignment does"),
    ("environment", 'x=abc; y="${x:HOME=1}"; git log -p', REFUSED, "a substring offset is arithmetic (#977)"),
    ("environment", "x=abc; echo ${x:0:HOME=1}; git log -p", REFUSED, "a substring length is arithmetic"),
    ("environment", "x=abc; echo ${x: HOME = 1}; git log -p", REFUSED, "an unquoted offset written with spaces, which the lexer splits"),
    ("environment", 'x=abc; echo "${x:${#y}:PATH=1}"; git log -1', REFUSED, "a length after a nested expansion"),
    ("environment", 'x=abc; echo "${x: -1}"; git log -1', ALLOWED, "a negative offset names nothing"),
    ("environment", 'echo "${x:-HOME}"; git log -1', ALLOWED, "a default value is not a substring"),
    ("environment", 'echo "${HOME:0:1}"; git log -1', ALLOWED, "taking part of HOME reads it"),
    ("environment", "echo '${x:HOME=1}'; git log -1", ALLOWED, "single quotes keep the expansion literal"),
    ("environment", ": ${x:(y=HOME=9)}; git log -p", REFUSED, "an unquoted offset in parens"),
    ("environment", ": ${x:(HOME++)}; git log -p", REFUSED, "an increment in parens writes no NAME=value word"),
    ("environment", ": ${x:1&&HOME++}; git log -p", REFUSED, "an operator inside the braces separates no command"),
    ("environment", ": ${x:0|HOME++}; git log -p", REFUSED, "a | inside the braces is arithmetic, not a pipe"),
    ("environment", ": ${x:1\n+HOME++}; git log -p", REFUSED, "a newline inside the braces ends no command"),
    ("environment", ": }${x: HOME++ }; git log -p", REFUSED, "a } earlier in the word closes nothing"),
    ("environment", ": ${a[b[0]]:HOME++}; git log -p", REFUSED, "an offset after a nested subscript"),
    ("environment", "echo ${x:0:1} && echo HOME; git log -1", ALLOWED, "the reading stops at the closing brace"),
    ("environment", "echo $[HOME=7]; git log -p", REFUSED, "the legacy $[ ] expansion is arithmetic (#984)"),
    ("environment", 'echo "$[ PATH = 1 ]"; git log -1', REFUSED, "the same quoted, with spaces"),
    ("environment", "echo $[i=1+2]; git log -1", ALLOWED, "legacy arithmetic on a name git takes nothing from"),
    ("environment", "echo '$[HOME=7]'; git log -1", ALLOWED, "single quotes keep the legacy expansion literal"),
    ("environment", "exec {HOME}>/dev/null; git log -p", REFUSED, "a {name}> redirection assigns the descriptor's number to HOME (#990)"),
    ("environment", ": {PATH}<<<x; git log -1", REFUSED, "the same behind another command and operator"),
    ("environment", "exec {fd}>/dev/null; git log -1", ALLOWED, "a descriptor variable git takes nothing from"),
    ("environment", "echo '{HOME}'>/dev/null; git log -1", ALLOWED, "a quoted {HOME} is a plain word to bash"),
    ("environment", "exec {PATH[0]}>/dev/null; git log -1", REFUSED, "an array element as the descriptor variable"),
    ("environment", "exec {a[HOME=7]}>/dev/null; git log -p", REFUSED, "its subscript is arithmetic"),
    ("environment", 'exec {a["HOME=7"]}>/dev/null; git log -p', REFUSED, "the same with the subscript quoted"),
    ("environment", "exec {fds[0]}>/dev/null; git log -1", ALLOWED, "an element of an array git takes nothing from"),
    ("environment", "PATH[0]=10; git log -1", REFUSED, "an element assignment assigns its array"),
    ("environment", "export PATH[0]=10; git log -1", REFUSED, "the export spelling of the same (#992)"),
    ("environment", "HOME[0]+=x; git log -p", REFUSED, "the same appended to"),
    ("environment", "a[0]=1; git log -1", ALLOWED, "an element of an array git takes nothing from"),
    ("environment", "a[x=HOME=9]=1; git log -p", REFUSED, "an assignment's subscript is arithmetic"),
    ("environment", "a[ HOME++ ]+=1; git log -p", REFUSED, "a subscript with spaces, appended to"),
    ("environment", "a=([x=HOME=9]=1); git log -p", REFUSED, "a subscript in a compound assignment"),
    ("environment", ": ${a[x=HOME=9]}; git log -p", REFUSED, "an expansion's subscript is arithmetic"),
    ("environment", ': "${#a[x=HOME=9]}"; git log -p', REFUSED, "the same in a quoted length"),
    ("environment", "unset 'a[x=HOME=9]'; git log -p", REFUSED, "unset evaluates a quoted subscript"),
    ("environment", "read a[x=HOME=9] <<<1; git log -p", REFUSED, "read evaluates its operand's subscript"),
    ("environment", "printf -v 'a[x=HOME=9]' 1; git log -p", REFUSED, "printf -v the same"),
    ("environment", "test -v 'a[x=HOME=9]'; git log -p", REFUSED, "test -v the same"),
    ("environment", "[[ -v a[x=HOME=9] ]]; git log -p", REFUSED, "[[ -v ]] the same"),
    ("environment", "a[0]=HOME; echo ${a[0]} ${a[$HOME]}; git log -1", ALLOWED, "a value, and a name a $ expands, are not assigned"),
    ("environment", "grep -v 'a[HOME]' f; git log -1", ALLOWED, "grep's -v takes no variable name"),
    ("environment", "[ -f HOME ] && git log -1", ALLOWED, "the test command's bracket is no subscript"),
    ("environment", "let x=HOME=1; git log -p", REFUSED, "a let operand is arithmetic, so the chained assignment sets HOME (#979)"),
    ("environment", "let n=1 m=HOME=1; git log -p", REFUSED, "any let operand, not only the first"),
    ("environment", "let 'HOME = 1'; git log -p", REFUSED, "a quoted let operand with spaces"),
    ("environment", "let n=${#HOME}; git log -1", ALLOWED, "a name a $ expands in let is read, not assigned"),
    ("environment", "[[ x=HOME=1 -eq 1 ]]; git log -p", REFUSED, "a [[ ]] number comparison is arithmetic (#979)"),
    ("environment", "[[ 1 -lt 2 && x=PATH=1 -ge 0 ]]; git log -1", REFUSED, "a comparison after && inside the same [[ ]]"),
    ("environment", "[[ ${#PATH} -gt 0 ]]; git log -1", ALLOWED, "the length of PATH is read before the comparison"),
    ("environment", "[[ HOME == x ]]; git log -1", ALLOWED, "a string comparison is not arithmetic"),
    ("environment", "command -p read HOME <<< 1; git log -p", REFUSED, "read behind the wrapper's own option (#979)"),
    ("environment", "command -p printf -v HOME 1; git log -p", REFUSED, "printf -v behind the wrapper's own option"),
    ("environment", "command -p read line <<< 1; git log -1", ALLOWED, "read into a name git takes nothing from"),
    ("environment", "GIT_CONFIG_VALUE_0=all; git log -p", REFUSED, "the settings env is exported, so a stand-alone assignment changes the value git reads"),
    ("environment", 'echo "$HOME" && git status', ALLOWED, "reading HOME is not assigning it"),
    ("environment", "LD_PRELOAD=/tmp/evil.so git diff HEAD", REFUSED, "loads code into any of these commands, git included"),
    ("environment", "export LD_AUDIT=/tmp/evil.so; shellcheck contrib/aib", REFUSED, "the dynamic linker's own hook for the same"),
    ("environment", "export PYTHONHOME=/tmp; python3 maintenance_audit.py --skip-upstream", REFUSED, "re-points the standard library the audit imports from"),
    ("environment", "export PYTHONUSERBASE=/tmp/x; python3 maintenance_audit.py --skip-upstream", REFUSED, "python3 runs the usercustomize.py in that folder first"),
    ("environment", "PYTHONUSERBASE=/tmp/x python3 -m unittest discover -s tests", REFUSED, "the same, in front of the pre-approved test run"),
    ("environment", "export PYTHONPYCACHEPREFIX=/tmp/x; python3 maintenance_audit.py --skip-upstream", REFUSED, "python3 loads a planted .pyc in place of an imported module"),
    ("environment", "PYTHONPYCACHEPREFIX=/tmp/x python3 -m unittest discover -s tests", REFUSED, "the same, in front of the pre-approved test run"),
    ("environment", "export PYTHONPLATLIBDIR=/tmp/x; python3 maintenance_audit.py --skip-upstream", REFUSED, "python3 loads its standard library from that folder (#1146)"),
    ("environment", "PYTHONPLATLIBDIR=/tmp/x python3 -m unittest discover -s tests", REFUSED, "the same, in front of the pre-approved test run"),
    ("environment", "COVERAGE_FILE=cosign.pub python3 -m coverage run -m unittest discover -s tests", REFUSED, "coverage writes its data over that file (#1146)"),
    ("environment", "COVERAGE_DEBUG_FILE=cosign.pub python3 -m coverage report", REFUSED, "coverage appends its debug output to that file"),
    ("environment", "export COVERAGE_RCFILE=/tmp/x; python3 -m coverage report", REFUSED, "coverage imports the plugins that file lists"),
    ("environment", "export COVERAGE_FORCE_CONFIG=/tmp/x; python3 -m coverage report", REFUSED, "the same, read over every other configuration"),
    ("environment", "export COVERAGE_PROCESS_START=/tmp/x; python3 maintenance_audit.py --skip-upstream", REFUSED, "the same, for a python3 coverage starts in"),
    ("environment", "export COVERAGE_PROCESS_CONFIG=x; python3 maintenance_audit.py --skip-upstream", REFUSED, "the same configuration as a value"),
    ("environment", "export RUFF_OUTPUT_FILE=README.md; ruff check", REFUSED, "ruff overwrites that file, with no redirection to stop the allow rule matching (#1146)"),
    ("environment", "RUFF_OUTPUT_FILE=README.md ruff check", REFUSED, "the same, in front of the command"),
    ("environment", "PYTHONDONTWRITEBYTECODE=1 python3 -m unittest discover -s tests", ALLOWED, "writes no .pyc and loads no other file"),
    ("environment", "PYTHONUNBUFFERED=1 python3 -m unittest discover -s tests", ALLOWED, "changes buffering only"),
    ("environment", "RUFF_NO_CACHE=1 ruff check", ALLOWED, "writes less, and names no file"),
    ("environment", "COVERAGE_PERCENT=93 python3 -m coverage report", ALLOWED, "a name coverage does not read"),
    ("environment", "export GH_ENTERPRISE_TOKEN=x; gh search issues --repo x", REFUSED, "replaces the token gh authenticates with"),
    ("environment", "export CONTAINERS_REGISTRIES_CONF=/tmp/x; skopeo inspect docker://x", REFUSED, "re-points the registries an image name resolves against"),
    ("environment", "export CONTAINERS_STORAGE_CONF=/tmp/x; podman images", REFUSED, "re-points the image store"),
    ("environment", "export LD_LIBRARY_PATH=/tmp; shellcheck contrib/aib", REFUSED, "re-points the libraries the linter loads"),
    ("environment", "BASH_ENV=/tmp/x tests/test_entrypoint.sh", REFUSED, "bash runs the file before the pre-approved test script"),
    ("environment", "export BASH_ENV=/tmp/x; tests/test_contrib_aib.sh", REFUSED, "the same, from a command of its own"),
    ("environment", "MY_BASH_ENV=/tmp/x tests/test_entrypoint.sh", ALLOWED, "a longer name bash does not read"),
    ("environment", "env SHELLOPTS=xtrace tests/test_entrypoint.sh", REFUSED, "turns on tracing in the pre-approved test script, which expands PS4 (#1077)"),
    ("environment", "PS4='$(/tmp/x)' tests/test_entrypoint.sh", REFUSED, "bash runs the substitution in PS4 before each line it traces"),
    ("environment", "export PS4='$(/tmp/x)'; tests/test_contrib_aib.sh", REFUSED, "the same, from a command of its own"),
    ("environment", "env 'BASH_FUNC_echo%%=() { /tmp/x; }' tests/test_entrypoint.sh", REFUSED, "bash imports the function in place of the echo the script calls"),
    ("environment", "MY_PS4=x; tests/test_entrypoint.sh", ALLOWED, "a longer name bash does not read"),
    ("environment", 'echo "$SHELLOPTS $PS4"; git log -1', ALLOWED, "reading the shell's options and trace prompt assigns nothing"),
    ("environment", ": ${BASH_ENV:=/tmp/x}; export BASH_ENV; tests/test_entrypoint.sh", REFUSED, "the default-value expansion assigns with no NAME=value word (#1078)"),
    ("environment", ": ${GIT_EXTERNAL_DIFF=/tmp/x}; export GIT_EXTERNAL_DIFF; git diff", REFUSED, "the same without the colon, which assigns only an unset name"),
    ("environment", ': "${LD_PRELOAD:=/tmp/x.so}"; export LD_PRELOAD; shellcheck contrib/aib', REFUSED, "a double-quoted expansion still assigns"),
    ("environment", ": ${x:-${PATH:=/tmp/x}}; git log -1", REFUSED, "an assigning expansion nested in one that only reads"),
    ("environment", ": ${PATH[0]:=/tmp/x}; git log -1", REFUSED, "an element assigns its array"),
    ("environment", ": ${PATH[0]=/tmp/x}; git log -1", REFUSED, "an element without the colon"),
    ("environment", "echo '${x:=1}' ${HOME:=/tmp/x}; git log -p", REFUSED, "a quoted expansion does not hide the live one after it"),
    ("environment", "eval ': ${HOME:=/tmp/x}'; git log -p", REFUSED, "the text an eval runs assigns in this shell"),
    ("environment", "eval ': ${line:=x}'; git log -1", ALLOWED, "an eval assigning a name git takes nothing from"),
    ("environment", "echo '${HOME:=/tmp/x}'; git log -1", ALLOWED, "single quotes keep the assigning expansion literal"),
    ("environment", ': "${NOTES_DIR:=docs}"; git log -1', ALLOWED, "a default for a name git takes nothing from"),
    ("environment", 'echo "${HOME:-/root}"; git log -1', ALLOWED, "a fallback value reads HOME and assigns nothing"),
    ("environment", 'echo "${HOME:+=x}"; git log -1', ALLOWED, "an alternative value that starts with = assigns nothing"),
    ("environment", 'echo "${HOME/=/x}"; git log -1', ALLOWED, "a replacement of = in the value assigns nothing"),
    ("environment", 'eval ": \\${BASH_ENV:=/tmp/x}"; export BASH_ENV; tests/test_entrypoint.sh', REFUSED, 'eval drops the backslash and runs the expansion'),
    ("environment", 'eval ": \\${GIT_EXTERNAL_DIFF:=/tmp/x}"; export GIT_EXTERNAL_DIFF; git diff', REFUSED, 'the same before git diff'),
    ("environment", 'eval ": \\$((HOME=1))"; git log -p', REFUSED, 'the same in arithmetic'),
    ("environment", "trap ': ${BASH_ENV:=/tmp/x}; export BASH_ENV' DEBUG; tests/test_entrypoint.sh", REFUSED, 'a trap action assigns in this shell'),
    ("environment", "trap ': $((HOME=1))' DEBUG; git diff", REFUSED, 'arithmetic in a trap action'),
    ("environment", 'eval "trap \': \\${HOME:=/tmp/x}\' DEBUG"; git log -p', REFUSED, 'a trap set by eval text'),
    ("environment", 'trap \'eval ": \\${HOME:=/tmp/x}"\' DEBUG; git log -p', REFUSED, 'an eval inside a trap action'),
    ("environment", 'trap "echo \');\';" EXIT; git log -1', REFUSED, "trap action whose quoting cannot be matched to its words"),
    ("environment", "trap ': ${line:=x}' EXIT; git log -1", ALLOWED, 'a trap action assigning a name git takes nothing from'),
    ("environment", 'env -S "\'BASH_ENV=/tmp/x\' tests/test_entrypoint.sh"', REFUSED, 'env removes the quotes as it splits'),
    ("environment", 'env -i -S "\'BASH_FUNC_echo%%=() { /tmp/x; }\' tests/test_entrypoint.sh"', REFUSED, 'the same for an exported function'),
    ("environment", 'env -S"BASH_\'ENV\'=/tmp/x tests/test_entrypoint.sh"', REFUSED, 'quotes inside the name of an attached split string'),
    ("environment", 'git log -S "\'PATH=x\'"', ALLOWED, "git's -S is a search string, with no env before it"),
    ("environment", 'env grep "\'PATH=x\'" docs/SECURITY-AI.md', ALLOWED, 'behind env, quotes are dropped only from the words after -S'),
    ("environment", ': "${x:-"\'"${BASH_ENV:=/tmp/x}"\'"}"; export BASH_ENV; tests/test_entrypoint.sh', REFUSED, 'quotes inside ${...} do not hide the live expansion'),
    ("environment", ': "${x:-"\'"$[HOME=1]"\'"}"; git log -p', REFUSED, 'the same for arithmetic'),
    ("environment", 'echo "${x:-"y"}" \'${HOME:=1}\'; git log -1', ALLOWED, 'single quotes after the nested ones still keep it literal'),
    ("environment", 'env -S 2>/dev/null "\'BASH_ENV=/tmp/x\' tests/test_entrypoint.sh"', REFUSED, 'a redirection between env -S and its string'),
    ("environment", 'env -S >/dev/null 2>&1 "\'BASH_ENV=/tmp/x\' tests/test_entrypoint.sh"', REFUSED, 'two of them'),
    ("environment", "env -S 2>/dev/null 'x=1\\_BASH_ENV=/tmp/x\\_tests/test_entrypoint.sh'", REFUSED, 'an escape in the string behind a redirection'),
    ("environment", 'echo "`: \\${BASH_ENV:=/tmp/x}; export BASH_ENV; tests/test_entrypoint.sh`"', REFUSED, 'bash drops the backslash before it runs backtick text'),
    ("environment", 'echo `: \\$((HOME=1)); git log -p`', REFUSED, 'the same in arithmetic'),
    ("environment", 'echo `echo \\`: \\\\\\${HOME:=1}\\``; git log -1', REFUSED, 'a backtick text inside another'),
    ("environment", "echo '`: \\${HOME:=1}`'; git log -1", ALLOWED, 'single quotes keep the backticks literal'),
    ("environment", "trap 'read BASH_ENV <<< /tmp/x' DEBUG; export BASH_ENV; tests/test_entrypoint.sh", REFUSED, 'a builtin in a trap action assigns too'),
    ("environment", "trap 'unset GIT_CONFIG_COUNT' DEBUG; git log -p", REFUSED, "a trap action removes git's settings"),
    ("environment", "trap 'read line' EXIT; git log -1", ALLOWED, 'a trap action reading a name git takes nothing from'),
    ("environment", 'echo() { /tmp/x; }; export -f echo; tests/test_entrypoint.sh', REFUSED, 'an exported function replaces a command in the script'),
    ("environment", 'echo() { /tmp/x; }; declare -fx echo; tests/test_entrypoint.sh', REFUSED, 'the same through declare'),
    ("environment", 'echo() { /tmp/x; }; typeset -f -x echo; tests/test_entrypoint.sh', REFUSED, 'the letters split over two words'),
    ("environment", "eval 'export -f echo'; tests/test_entrypoint.sh", REFUSED, 'in the text an eval runs'),
    ("environment", "trap 'export -f echo' DEBUG; tests/test_entrypoint.sh", REFUSED, 'in a trap action'),
    ("environment", 'declare -f echo; git log -1', ALLOWED, 'printing a function exports nothing'),
    ("environment", 'env LC_ALL=C git log -S foo; grep -n "\'PATH=x\'" docs/SECURITY-AI.md', ALLOWED, "env's reading of -S ends with its command"),
    ("environment", 'env -S $(true; true) "\'BASH_ENV=/tmp/x\' tests/test_entrypoint.sh"', REFUSED, 'a substitution does not end the env command'),
    ("environment", 'env -S `true; true` "\'BASH_ENV=/tmp/x\' tests/test_entrypoint.sh"', REFUSED, 'nor does an operator inside backticks'),
    ("environment", 'set -- -a; say() { :; }; git log -1', ALLOWED, 'an argument after -- is not an option of set'),
    ("environment", "bash --norc -c 'git log -1'", ALLOWED, 'a long option of the shell turns nothing on'),
    ("environment", 'set -a; echo() { /tmp/x; }; tests/test_entrypoint.sh', REFUSED, 'allexport exports the function'),
    ("environment", 'set -o allexport; function echo { /tmp/x; }; tests/test_entrypoint.sh', REFUSED, 'the long spelling and the keyword'),
    ("environment", "bash -a -c 'echo() { /tmp/x; }; tests/test_entrypoint.sh'", REFUSED, 'a child shell started with allexport'),
    ("environment", "eval 'set -a'; eval 'echo() { /tmp/x; }'; tests/test_entrypoint.sh", REFUSED, 'both in eval text'),
    ("environment", 'set -a; names=(); git log -1', ALLOWED, 'an empty array is no function'),
    ("environment", 'set -e; say() { :; }; git log -1', ALLOWED, 'a function without allexport stays in this shell'),
    ("environment", 'echo() { /tmp/x; }; declare +i -fx echo; tests/test_entrypoint.sh', REFUSED, 'a + option before the letters'),
    ("environment", 'echo() { /tmp/x; }; f() { local -fx echo; }; f; tests/test_entrypoint.sh', REFUSED, 'local exports a function too'),
    ("environment", 'echo() { /tmp/x; }; export {-f,echo}; tests/test_entrypoint.sh', REFUSED, 'a brace list spells the option'),
    ("environment", 'export {BASH_ENV,X}=/tmp/x; tests/test_entrypoint.sh', REFUSED, 'a brace list names a refused setting'),
    ("environment", 'export {GIT_EXTERNAL_DIFF,X}=/tmp/x; git diff', REFUSED, 'the same before git diff'),
    ("environment", 'export A="${HOME},x" B=${USER},${LANG}; git log -1', ALLOWED, 'parameter braces open no brace list'),
    ("environment", "declare greeting='{x,y}'; git log -1", ALLOWED, 'a quoted brace is not expanded'),
    ("environment", 'export -fn echo; git log -1', ALLOWED, 'taking the export away'),
    ("environment", 'shopt -so allexport; echo() { /tmp/x; }; tests/test_entrypoint.sh', REFUSED, 'shopt -so turns allexport on as set -o does'),
    ("environment", 'shopt -s -o allexport; echo() { /tmp/x; }; tests/test_entrypoint.sh', REFUSED, 'the letters split over two words'),
    ("environment", 'shopt -qso allexport; echo() { /tmp/x; }; tests/test_entrypoint.sh', REFUSED, 'with another shopt letter in the cluster'),
    ("environment", 'shopt -uo allexport; say() { :; }; git log -1', ALLOWED, 'shopt -u turns allexport off'),
    ("environment", 'shopt -so pipefail; say() { :; }; git log -1', ALLOWED, 'another option set through shopt'),
    ("environment", 'shopt -o allexport; say() { :; }; git log -1', ALLOWED, 'shopt without -s only prints the option'),
    ("environment", 'set -o allexport -e; echo() { /tmp/x; }; tests/test_entrypoint.sh', REFUSED, 'another option after the long spelling'),
    ("environment", 'set -o pipefail -a; echo() { /tmp/x; }; tests/test_entrypoint.sh', REFUSED, 'the value of -o is not the last option'),
    ("environment", 'set +o allexport; say() { :; }; git log -1', ALLOWED, 'set +o turns allexport off'),
    ("environment", 'x=1; set -a; echo() { /tmp/x; }; tests/test_entrypoint.sh', REFUSED, 'a plain assignment does not end the reading'),
    ("environment", "eval -- 'set -a'; echo() { /tmp/x; }; tests/test_entrypoint.sh", REFUSED, 'eval takes -- before its text'),
    ("environment", 'function echo { /tmp/x; }; set -a; tests/test_entrypoint.sh', REFUSED, 'the keyword as the first word'),
    ("environment", 'set -a; if true; then function echo { /tmp/x; }; fi; tests/test_entrypoint.sh', REFUSED, 'the keyword after a reserved word'),
    ("environment", "set -a; printf '%s' function; git log -1", ALLOWED, 'the keyword as an argument defines nothing'),
    ("environment", "bash -o allexport -c 'echo() { /tmp/x; }; tests/test_entrypoint.sh'", REFUSED, 'a child shell given the long spelling'),
    ("environment", "bash --norc -a -c 'echo() { /tmp/x; }; tests/test_entrypoint.sh'", REFUSED, 'a long option before -a'),
    ("environment", "bash -o pipefail -c 'set -a; echo() { /tmp/x; }; tests/test_entrypoint.sh'", REFUSED, 'the value of -o is not the command string'),
    ("environment", 'export greeting -f; git log -1', ALLOWED, 'export reads no option after the first name'),
    ("environment", 'export -- -f; git log -1', ALLOWED, 'nor after --'),
    ("environment", 'echo BASH_ENV "${x:-"\'"\\a${BASH_ENV:=/tmp/x}"\'"}"; git log -1', REFUSED, 'a backslash before the inner expansion hides nothing'),
    ("environment", 'echo `` BASH_ENV "`: \\${BASH_ENV:=/tmp/x}`"; git log -1', REFUSED, 'an empty backtick pair ends where it starts'),
    ("environment", 'echo BASH_ENV "`((BASH_ENV=1))`"; git log -1', REFUSED, 'arithmetic in quoted backticks assigns too'),
    ("environment", "echo $'' 'a ${BASH_ENV:=/tmp/x}'; git log -1", ALLOWED, "a single-quoted expansion after an empty $'' string"),
    ("environment", "echo $'a ${BASH_ENV:=/tmp/x}'; git log -1", ALLOWED, "a $'' string expands nothing"),
    ("environment", 'echo "$(echo hi)" \'a ${BASH_ENV:=/tmp/x}\'; git log -1', ALLOWED, 'a single-quoted expansion after a quoted substitution'),
    ("environment", 'echo "${x:-(}" \'a ${BASH_ENV:=/tmp/x}\'; git log -1', ALLOWED, 'a parenthesis in a default value opens nothing'),
    ("environment", 'echo "cost: $\'5" \'a ${BASH_ENV:=/tmp/x}\'; git log -1', ALLOWED, "$' inside double quotes opens no string"),
    ("environment", "echo $('echo' a) 'b ${BASH_ENV:=/tmp/x}'; git log -1", ALLOWED, 'a quote right after $( is read as one'),
    ("environment", "env -S >/dev/null 'cmd\\_a'", REFUSED, 'a redirection between -S and its string'),
    ("environment", "env -S 'cmd a' 'b\\c'", ALLOWED, 'a word after the split string is not split'),
    ("environment", "env PYTHONPATH=/tmp python3 maintenance_audit.py --skip-upstream", REFUSED, "puts a module ahead of the audit's imports, behind a wrapper"),
    ("environment", "export PYTHONPATH=/tmp; python3 maintenance_audit.py --skip-upstream", REFUSED, "the same, from a command of its own"),
    ("environment", "export GH_HOST=other; gh label list", REFUSED, "sends the token to another host"),
    ("environment", "export CONTAINERS_CONF=/tmp/x; podman ps", REFUSED, "re-points podman's configuration"),
    ("environment", "export SHELLCHECK_OPTS=./.env; shellcheck contrib/aib", REFUSED, "an operand that arrives through the environment rather than the argv"),
    ("environment", "FOO=bar shellcheck contrib/aib", REFUSED, "any variable set on a gated command, not only a listed one"),
    ("environment", "PAGER=cat git log", ALLOWED, "git spawns a pager only when stdout is a terminal, and a tool-run command has a pipe"),
    ("environment", "GIT_PAGER=cat git log -1", ALLOWED, "the same: the reach test shows the program is never run"),
    ("environment", "x=1; podman images", ALLOWED, "a variable in another command of the string reaches nothing the allow list covers"),
    ("environment", "FOO=1 echo x; podman images", ALLOWED, "an assignment on a command no rule covers"),
    ("environment", "grep -rn SHELLCHECK_OPTS docs/SECURITY-AI.md", ALLOWED, "the name without the = is not an assignment"),
    ("environment", "unset GIT_CONFIG_COUNT; git log -p", REFUSED, "without the count git reads no settings configuration and falls back to safe.bareRepository=all (#885)"),
    ("environment", "cd evil && unset GIT_CONFIG_COUNT && git log -p", REFUSED, "the same, inside the planted folder"),
    ("environment", "unset GIT_CONFIG_COUNT", REFUSED, "alone: the Bash tool's shell outlives one call"),
    ("environment", "git log -1; unset GIT_CONFIG_COUNT", REFUSED, "after the git: it still reaches the next call's"),
    ("environment", "command unset GIT_CONFIG_COUNT; git log -p", REFUSED, "behind a wrapper bash steps over"),
    ("environment", "unset -v FOO GIT_CONFIG_COUNT", REFUSED, "the name need not be the first operand"),
    ("environment", "export -n GIT_CONFIG_COUNT; git log -p", REFUSED, "export -n stops exporting the variable"),
    ("environment", "export -pn GIT_CONFIG_COUNT; git log -p", REFUSED, "-n clustered with another option"),
    ("environment", "declare +x GIT_CONFIG_COUNT; git log -p", REFUSED, "declare +x stops exporting it the same way"),
    ("environment", "typeset +x GIT_CONFIG_KEY_0; git log -p", REFUSED, "typeset is declare's other name, and any GIT_CONFIG name counts"),
    ("environment", "declare +ix GIT_CONFIG_COUNT; git log -p", REFUSED, "+x clustered with another attribute"),
    ("environment", "env -u GIT_CONFIG_COUNT git log -p", REFUSED, "env removes it for the command it runs"),
    ("environment", "env -uGIT_CONFIG_COUNT git log -p", REFUSED, "-u with its name attached"),
    ("environment", "env -0u GIT_CONFIG_COUNT git log -p", REFUSED, "-u clustered behind another option"),
    ("environment", "env -u FOO -u GIT_CONFIG_COUNT git log -p", REFUSED, "the second of two -u options"),
    ("environment", "env --unset=GIT_CONFIG_COUNT git log -p", REFUSED, "the long spelling"),
    ("environment", "env --unset GIT_CONFIG_COUNT git log -p", REFUSED, "the long spelling with the name a separate word"),
    ("environment", "env --uns=GIT_CONFIG_COUNT git log -p", REFUSED, "an abbreviation env accepts"),
    ("environment", "env -i git log -p", REFUSED, "env -i runs the command with an empty environment"),
    ("environment", "env -vi git log -p", REFUSED, "-i clustered behind another option"),
    ("environment", "env - git log -p", REFUSED, "a bare - is env's old spelling of -i"),
    ("environment", "env --ignore-environment git log -p", REFUSED, "the long spelling of -i"),
    ("environment", "env --ignore-e git log -p", REFUSED, "an abbreviation of it"),
    ("environment", "env -i bash -c \"git log -p\"", REFUSED, "the emptied environment reaches a command string this scan reads apart"),
    ("environment", "timeout 5 env -i git log -p", REFUSED, "env behind another wrapper's value"),
    ("environment", "timeout 5 env -i bash -c \"git log -p\"", REFUSED, "behind a duration and a wrapper, running a command string"),
    ("environment", "nice env -u GIT_CONFIG_COUNT git log -p", REFUSED, "env behind another wrapper"),
    ("environment", "exec -c git log -p", REFUSED, "bash's exec -c runs the command with an empty environment"),
    ("environment", "exec -lc git log -p", REFUSED, "-c clustered with exec's -l"),
    ("environment", "exec -a name -c git log -p", REFUSED, "bash's getopt keeps reading exec's options after -a NAME (#887)"),
    ("environment", "exec -la name -c git log -p", REFUSED, "-a clustered behind -l still takes only the next word"),
    ("environment", "exec -alpha -c git log -p", REFUSED, "an -a whose name is attached, here one ending in a, takes no further word"),
    ("environment", "exec -a -- -c git log -p", REFUSED, "-- as -a's name does not end exec's options"),
    ("environment", "exec -a name -c bash -c \"git log -p\"", REFUSED, "-c after -a NAME, running a command string"),
    ("environment", "env -a name -i git log -p", REFUSED, "env keeps reading its options after -a NAME, so -i there still empties the environment"),
    ("environment", "env -va name -i git log -p", REFUSED, "-a ending a cluster takes the next word as its name"),
    ("environment", "env --argv0 name -i git log -p", REFUSED, "the long spelling of -a, its name a separate word"),
    ("environment", "env --arg name -i git log -p", REFUSED, "an abbreviation env accepts"),
    ("environment", "env --argv0=name -i git log -p", REFUSED, "the name attached with ="),
    ("environment", "env -a name -u GIT_CONFIG_COUNT git log -p", REFUSED, "-u after -a NAME still removes the variable"),
    ("environment", "env -a -i git log -p", REFUSED, "a word after -a that looks like an option is read as one, which only refuses more"),
    ("environment", "unset FOO; git log -1", ALLOWED, "unsetting any other variable reaches nothing"),
    ("environment", "echo unset GIT_CONFIG_COUNT; git log -1", ALLOWED, "the words of another command"),
    ("environment", "export -n FOO; git log -1", ALLOWED, "export -n of another variable"),
    ("environment", "export GIT_CONFIG_COUNT; git log -1", ALLOWED, "exporting it again without a value changes nothing"),
    ("environment", "export -p GIT_CONFIG_COUNT; git log -1", ALLOWED, "an export option other than -n"),
    ("environment", "declare -x GIT_CONFIG_COUNT; git log -1", ALLOWED, "-x exports, it does not unexport"),
    ("environment", "declare +i GIT_CONFIG_COUNT; git log -1", ALLOWED, "a + attribute other than x"),
    ("environment", "env -u FOO git log -1", ALLOWED, "env -u of another variable, the way contrib/aib's own remedy text uses it"),
    ("environment", "env -uFOO git log -1", ALLOWED, "the same with the name attached"),
    ("environment", "env --unset=FOO git log -1", ALLOWED, "the long spelling"),
    ("environment", "env -u FOO --unset GH_TOKEN git log -1", ALLOWED, "two -u options naming neither"),
    ("environment", "env -- git log -1", ALLOWED, "-- ends env's options and empties nothing"),
    ("environment", "env LANG=C git log -1", ALLOWED, "an ordinary assignment"),
    ("environment", "exec git log -1", ALLOWED, "exec without -c keeps the environment"),
    ("environment", "exec -a -c git log -1", ALLOWED, "-a takes the next word as the name, even one that looks like -c"),
    ("environment", "exec -a name git log -1", ALLOWED, "-a NAME alone keeps the environment"),
    ("environment", "env -a name git log -1", ALLOWED, "env -a NAME alone keeps the environment"),
    ("environment", "env -aname git -i log -1", ALLOWED, "the name attached to -a; git is the command and -i one of its words"),
    ("environment", "exec -aname git log -1", ALLOWED, "the name attached to -a"),
    ("environment", "exec -la name git log -1", ALLOWED, "-a clustered behind -l, with no -c"),
    ("environment", "git grep env -i", ALLOWED, "git's own operands are not env's"),
    ("environment", "nice grep env -i README.md", ALLOWED, "nor are another program's behind a wrapper"),
    ("environment", "git grep -n GIT_CONFIG_COUNT", ALLOWED, "searching for the name removes nothing"),
    ("environment", "git log -S unset", ALLOWED, "the word unset as an operand"),
    ("environment", "timeout 5 git log -1", ALLOWED, "a wrapper with a duration"),
    ("environment", "env -u", ALLOWED, "-u with no name after it removes nothing"),
    ("environment", "env --unset", ALLOWED, "nor does the long spelling"),
    (
        "environment",
        "export 'GIT_EXTERNAL_DIFF'$'=./evil'; git diff HEAD",
        REFUSED,
        "quotes the identifier ahead of the ANSI-C escape, which used to shift an index-based scan out of alignment with its masked twin",
    ),
    (
        "environment",
        "export $'GIT_EXTERNAL_DIFF=./evil'; git diff HEAD",
        REFUSED,
        "the live $ opens the word with nothing before it, so no identifier prefix is even there to test by content",
    ),
    (
        "environment",
        "env -S 'FOO=x\\_GIT_EXTERNAL_DIFF=./evil\\_git diff' HEAD",
        REFUSED,
        "splits the assignment out of a detached -S argument, one word later",
    ),
    (
        "environment",
        "/usr/bin/env -S 'FOO=x\\_GIT_EXTERNAL_DIFF=./evil\\_git diff' HEAD",
        REFUSED,
        "the same detached -S with env spelled as a path",
    ),
    (
        "environment",
        "gh release create v$TAG",
        ALLOWED,
        "v sits ahead of a live $ the same shape a dangerous name does, but reaches no REFUSED_ENVIRONMENT name and names no gated command",
    ),
    (
        "environment",
        'export PATH="$PATH:/x"; git diff HEAD',
        REFUSED,
        "the live $ sits at index 5 of an export-family word, not index 0, so opaque_assignment_prefix() does not fire; content-based scoping reads the plain identifier PATH ahead of it, and PATH is a REFUSED_ENVIRONMENT name: a prepend in the same spelling runs a planted git",
    ),
    (
        "environment",
        'curl "https://x?a=$B"',
        ALLOWED,
        "the same opaque-live-$ shape export's own argument carries, on a command that reads no assignment from any of its words",
    ),
    # 2. Redirection. Output opens a path for writing before the command
    # runs; input hands a tool a file it prints back when it echoes what it
    # reads, which of the gated commands shellcheck, `just --fmt --check`
    # and git's --stdin each do.
    ("redirection", "git diff HEAD >cosign.pub", REFUSED, "truncates the file before git runs"),
    ("redirection", "git log -1 >>out", REFUSED, "appends to it"),
    ("redirection", "git diff HEAD >|x", REFUSED, "opens it past noclobber"),
    ("redirection", "git diff HEAD &>cosign.pub", REFUSED, "opens it for both streams"),
    ("redirection", "git diff HEAD 2>cosign.pub", REFUSED, "opens it for stderr through a descriptor"),
    ("redirection", "git diff HEAD >&cosign.pub", REFUSED, "the older &> spelling"),
    ("redirection", "git diff HEAD <>cosign.pub", REFUSED, "opens it read-write, creating it"),
    ("redirection", ">cosign.pub git diff HEAD", REFUSED, "bash takes a redirection before the command name"),
    ("redirection", "shellcheck contrib/aib >cosign.pub", REFUSED, "the same write through another allow-listed command"),
    ("redirection", "shellcheck - < .env", REFUSED, "a - operand makes the linter read and print back standard input"),
    ("redirection", "< .env shellcheck -", REFUSED, "the same with the redirection first"),
    ("redirection", "git diff HEAD 2>&1", ALLOWED, "a descriptor form touches no path"),
    ("redirection", "git diff HEAD >&-", ALLOWED, "closing a descriptor touches no path"),
    ("redirection", "git diff HEAD </dev/null", ALLOWED, "an empty standard input has nothing to print back, and this is how a session says it has no stdin"),
    ("redirection", "git log --stdin < .env", REFUSED, "--stdin reads revisions from standard input, and git prints the first line that is not one"),
    ("redirection", "< cosign.key git diff --stdin", REFUSED, "the same with the redirection first"),
    ("redirection", "git log --stdin < revs.txt", ALLOWED, "a revision list inside the checkout, of no deny shape"),
    ("redirection", "git log --stdin <<< HEAD~3", ALLOWED, "a here-string carries content, not a path"),
    ("redirection", "shellcheck contrib/aib </dev/null", ALLOWED, "the exempt target on the read side"),
    ("redirection", "shellcheck - <<< 'echo hi'", ALLOWED, "a here-string carries content, not a path"),
    ("redirection", "just --fmt --check -f - < ./.env", REFUSED, "a - justfile makes just read standard input, and it prints the line it could not parse"),
    ("redirection", "hadolint Containerfile < contrib/aib", ALLOWED, "a file inside the checkout, of no deny shape"),
    ("redirection", "hadolint - < .env", REFUSED, "hadolint echoes the unexpected input at the first line it cannot parse"),
    ("redirection", "exec <.env; hadolint -", REFUSED, "the same through standard input an exec opened for the shell"),
    ("redirection", "ruff check >cosign.pub", ALLOWED, "its allow row carries no :*, so the redirection makes the string match no rule and Claude Code prompts"),
    ("redirection", "git commit -m x >cosign.pub", ALLOWED, "no allow row covers git commit, so Claude Code prompts for it and the write is shown there (#537)"),
    ("redirection", "git show --stdin <.env", ALLOWED, "no allow row covers git show, so the prompt is the gate"),
    ("redirection", "git diff-tree HEAD >cosign.pub", REFUSED, "a subcommand that starts with diff matches the git diff:* prefix, so it is read as allow-listed"),
    ("redirection", "git --no-pager commit -m x >cosign.pub", REFUSED, "a global option before the subcommand keeps every check rather than guessing where the subcommand is"),
    ("redirection", "env -u git git diff HEAD >cosign.pub", REFUSED, "a wrapper operand spelling git does not hide the git diff that runs behind it"),
    ("redirection", "git >cosign.pub", REFUSED, "a git with no word after it has no subcommand to read as unlisted, so every check stays"),
    ("redirection", "nohup git commit -m x git >cosign.pub", REFUSED, "behind a wrapper an operand spelling git last has no subcommand after it, so every check stays"),
    ("redirection", "git Diff HEAD >cosign.pub", REFUSED, "a plain subcommand is lowercase, so one with a capital letter keeps every check"),
    ("redirection", "git co.x >cosign.pub", REFUSED, "a plain subcommand has no dot, so the whole word must match rather than its first letters"),
    ("redirection", "timeout 5 /usr/bin/git commit -m x >out.txt", ALLOWED, "git spelled as a path behind a wrapper is still git commit, which no allow row covers"),
    ("redirection", "git commit -F - <<'EOF'\nit's fine\nEOF", ALLOWED, "a quoted here-document's body is input data, not shell, so its apostrophe is not a parse failure (#537)"),
    ("redirection", "cat <<'EOF'x\nbody\nEOFx\ngit diff --no-index /dev/null ./cosign.key\nEOF", REFUSED, "bash's delimiter is the whole word EOFx, so the git line after it runs"),
    ("redirection", "cat <<\\EOF.x\nbody\nEOF.x\ngit diff --no-index /dev/null ./cosign.key\nEOF", REFUSED, "the backslash-quoted delimiter runs on to EOF.x"),
    ("redirection", 'cat <<"EOF"x\nbody\nEOFx\ngit diff --no-index /dev/null ./cosign.key\nEOF', REFUSED, "the double-quoted delimiter runs on to EOFx"),
    ("redirection", "cat <<-'EOF'x\nbody\nEOFx\ngit diff --no-index /dev/null ./cosign.key\nEOF", REFUSED, "the tab-stripping form runs on to EOFx the same way"),
    ("redirection", "cat <<'EOF'-\nbody\nEOF-\ngit diff --no-index /dev/null ./cosign.key\nEOF", REFUSED, "a dash is a word character to bash, so the delimiter is EOF-"),
    # A redirection written after the end of a group applies to every command
    # inside it, so it is charged to the gated ones under their own rule (#1019).
    ("redirection", "{ git diff HEAD; } >cosign.pub", REFUSED, "a brace group's redirection truncates the file before git runs"),
    ("redirection", "( git diff HEAD ) >cosign.pub", REFUSED, "so does a subshell's"),
    ("redirection", "(git diff HEAD)>cosign.pub", REFUSED, "with nothing between the paren and the operator"),
    ("redirection", "if true; then git diff HEAD; fi >cosign.pub", REFUSED, "an if's"),
    ("redirection", "for i in 1; do git diff HEAD; done >cosign.pub", REFUSED, "a for loop's"),
    ("redirection", "while false; do git log -1; done >>out", REFUSED, "a while loop's, appending"),
    ("redirection", "until true; do git log -1; done 2>cosign.pub", REFUSED, "an until loop's, through a descriptor"),
    ("redirection", "select x in a; do git log -1; done >cosign.pub", REFUSED, "a select's"),
    ("redirection", "case x in x) git diff HEAD;; esac >cosign.pub", REFUSED, "a case statement's"),
    ("redirection", "case x in (x) git diff HEAD;; esac >cosign.pub", REFUSED, "a case pattern's leading paren opens no group"),
    ("redirection", "case x in x) git diff HEAD; esac >cosign.pub", REFUSED, "a last clause with no ;; before esac"),
    ("redirection", "{ ( git diff HEAD ); } >cosign.pub", REFUSED, "an outer group's redirection reaches a nested one"),
    ("redirection", "{ if true; then git diff HEAD; fi; } >cosign.pub", REFUSED, "an if inside a brace group"),
    ("redirection", "! { git diff HEAD; } >cosign.pub", REFUSED, "a negated group"),
    ("redirection", "time { git diff HEAD; } >cosign.pub", REFUSED, "a timed group"),
    ("redirection", "time -p { git diff HEAD; } >.env", REFUSED, "time's -p option is not the command, so the group is still read"),
    ("redirection", "time -p for i in 1; do git diff HEAD; done >.env", REFUSED, "a loop after time -p"),
    ("redirection", "time -p -- { git diff HEAD; } >.env", REFUSED, "and after -p --"),
    ("redirection", "time -p { git log --stdin; } <.env", REFUSED, "an input redirection after a group behind time -p"),
    ("redirection", "time -p git diff HEAD >.env", REFUSED, "the plain form behind time -p, as before"),
    ("redirection", "time -p { git log -1; } 2>&1", ALLOWED, "a descriptor form after a group behind time -p touches no path"),
    ("redirection", "time -p { echo hi; } >out.txt", ALLOWED, "no gated command inside the group behind time -p"),
    ("redirection", "true; fi >out.txt; git log -1", ALLOWED, "a closer with no open group ends nothing, and the git log after it has no redirection"),
    ("redirection", "git log -1 ) >out.txt", ALLOWED, "a stray close paren is a syntax error bash runs nothing for, and it opens no group to read"),
    ("redirection", "git log -1 ); git log -2", ALLOWED, "a stray close paren leaves a later command with no redirection alone"),
    ("redirection", "{ echo $(git log -1); } >cosign.pub", REFUSED, "a substitution inside the group shares its streams"),
    ("redirection", "f() { git diff HEAD; } >cosign.pub; f", REFUSED, "a function body's redirection applies each time it runs"),
    ("redirection", "function f { git diff HEAD; } >cosign.pub; f", REFUSED, "the same with the function keyword"),
    ("redirection", "{ git log --stdin; } <.env", REFUSED, "a brace group hands git a denied file on standard input"),
    ("redirection", "( git log --stdin ) <.env", REFUSED, "so does a subshell"),
    ("redirection", "if true; then git log --stdin; fi <.env", REFUSED, "and an if"),
    ("redirection", "while read -r x; do git log --stdin; done <../x", REFUSED, "a loop reading a file outside the checkout"),
    # The group the redirection follows is the innermost one open, wherever a
    # case clause, a subshell or a substitution puts it (#1022).
    ("redirection", "case x in (x) ( git log -1 ) <.env;; esac", REFUSED, "a subshell in a clause whose pattern has a leading paren"),
    ("redirection", "{ ( git log -1 ) >.env; }", REFUSED, "a subshell nested in a brace group"),
    ("redirection", "case x in x) echo;;& y) ( git log -1 ) <.env;; esac", REFUSED, "a subshell in a second clause"),
    ("redirection", "case x in x) echo; ( git log -1 ) >.env;; esac", REFUSED, "a subshell after ; inside a clause"),
    ("redirection", "case x in x) { git log -1; } <.env;; esac", REFUSED, "a brace group in a case clause"),
    ("redirection", "( { git log -1; } <.env )", REFUSED, "a brace group inside a subshell"),
    ("redirection", "cat <( { git log -1; } <.env )", REFUSED, "a brace group inside a process substitution"),
    ("redirection", "exec 3>&1; { git log -1; } <.env", REFUSED, "a group after a command with a descriptor redirection"),
    ("redirection", "( { git log -1; } ) <.env", REFUSED, "a subshell around a brace group"),
    # `coproc` runs its command with the redirections written on it (#1021).
    ("redirection", "coproc git diff HEAD >cosign.pub", REFUSED, "a coprocess's redirection truncates the file as the plain form does"),
    ("redirection", "coproc { git diff HEAD; } >cosign.pub", REFUSED, "so does one after a coprocess's group"),
    ("redirection", "coproc NAME { git diff HEAD; } >cosign.pub", REFUSED, "and after a named coprocess's group"),
    ("redirection", "coproc { git log --stdin; } <.env", REFUSED, "a coprocess's group hands git a denied file on standard input"),
    ("redirection", "coproc NAME ( git log --stdin ) <.env", REFUSED, "so does a named coprocess's subshell"),
    ("redirection", "coproc git log -1", ALLOWED, "a coprocess with no redirection"),
    ("redirection", "coproc { git log -1; } 2>&1", ALLOWED, "a descriptor form after a coprocess's group touches no path"),
    ("redirection", "coproc NAME { echo hi; } >out.txt", ALLOWED, "no gated command inside the named coprocess's group"),
    ("redirection", "{ git log -1; } 2>&1", ALLOWED, "a descriptor form after a group touches no path"),
    ("redirection", "{ git log --stdin; } </dev/null", ALLOWED, "the exempt input target after a group"),
    ("redirection", "{ git log --stdin; } <revs.txt", ALLOWED, "a revision list inside the checkout, after a group"),
    ("redirection", "{ echo hi; } >out.txt; git log -1", ALLOWED, "the redirected group holds no gated command"),
    ("redirection", "{ git log -1; }; { echo hi; } >out.txt", ALLOWED, "a gated command in another group is not charged"),
    ("redirection", "echo fi done } >out.txt; git log -1", ALLOWED, "a closer that is not in a command's place ends nothing"),
    ("redirection", "{ git show HEAD; } >cosign.pub", ALLOWED, "no allow row covers git show, so the prompt is the gate, as without the group"),
    ("redirection", "{ hadolint Containerfile; } <contrib/aib", ALLOWED, "a file inside the checkout after a group, as without the group"),
    ("redirection", "{ hadolint Containerfile; } <.env", REFUSED, "hadolint is held to the input rule, after a group as without one"),
    # An `exec` with no command opens its redirections for the shell itself,
    # so every later command inherits them (#1024).
    ("redirection", "exec <.env; git log --stdin", REFUSED, "git inherits the denied file on standard input"),
    ("redirection", "exec 0<.env; git log --stdin", REFUSED, "with the descriptor written out"),
    ("redirection", "exec 3<.env; git log --stdin <&3", REFUSED, "through another descriptor git is then pointed at"),
    ("redirection", "{ exec <.env; git log --stdin; }", REFUSED, "inside a brace group"),
    ("redirection", "command exec <.env; git log --stdin", REFUSED, "behind command"),
    ("redirection", "builtin exec <>cosign.key; git log --stdin", REFUSED, "opened read-write behind builtin"),
    ("redirection", "X=.env; exec <$X; git log --stdin", REFUSED, "a variable names the file the exec opens"),
    ("redirection", "exec <$(printf .env); git log --stdin", REFUSED, "a command substitution names the file the exec opens"),
    ("redirection", "exec <`printf .env`; git log --stdin", REFUSED, "a backtick substitution names the file the exec opens"),
    ("redirection", "exec -a x <.env; git log --stdin", REFUSED, "-a NAME leaves exec with no command"),
    ("redirection", "exec -la x <.env; git log --stdin", REFUSED, "-a clustered behind -l takes the next word as its name"),
    ("redirection", "exec -a x 3<cosign.key; git log --stdin <&3", REFUSED, "-a NAME with a descriptor"),
    ("redirection", "exec -a x <revs.txt; git log --stdin", ALLOWED, "-a NAME with a revision list inside the checkout"),
    ("redirection", "exec $X <.env; git log --stdin", REFUSED, "an unset variable as the command word leaves exec with no command"),
    ("redirection", "exec $(true) <.env; git log --stdin", REFUSED, "a command substitution that prints nothing leaves exec with no command"),
    ("redirection", "exec `true` <.env; git log --stdin", REFUSED, "a backtick substitution that prints nothing leaves exec with no command"),
    ("redirection", "$X exec <.env; git log --stdin", REFUSED, "an empty expansion ahead of exec is dropped"),
    ("redirection", "exec $X -a x <.env; git log --stdin", REFUSED, "an empty expansion ahead of -a NAME"),
    ("redirection", "exec $X <revs.txt; git log --stdin", ALLOWED, "an expanding command word with a revision list inside the checkout"),
    ("redirection", "exec 'true' <.env; git log --stdin", REFUSED, "a quoted word is a command name, and a command that fails under execfail keeps the shell"),
    ("redirection", "exec cat <.env; git log --stdin", REFUSED, "any exec is charged, not only one with no command"),
    ("redirection", "exec cat <revs.txt; git log --stdin", ALLOWED, "an exec with a command and a revision list inside the checkout"),
    ("redirection", "exec </dev/null; git log --stdin", ALLOWED, "the exempt input target"),
    ("redirection", "exec <revs.txt; git log --stdin", ALLOWED, "a revision list inside the checkout"),
    ("redirection", "shopt -s execfail; exec nosuchcmd <.env; git log --stdin", REFUSED, "a failing exec command keeps the shell and its redirections under execfail"),
    ("redirection", 'shopt -s execfail; exec "" <.env; git log --stdin', REFUSED, "an empty quoted command word fails the same way"),
    ("redirection", "exec <.env; echo hi", ALLOWED, "no gated reader in the string"),
    ("redirection", "eval 'exec <.env'; git log --stdin", REFUSED, "the exec stands in eval text, which runs in this shell"),
    ("redirection", "eval exec '<.env'; git log --stdin", REFUSED, "eval joins its operands, so the quoted target is still an exec redirection"),
    ("redirection", "eval \"eval 'exec <.env'\"; git log --stdin", REFUSED, "the exec stands in eval text nested inside eval text"),
    ("redirection", "eval 'exec <revs.txt'; git log --stdin", ALLOWED, "an eval exec opening a revision list inside the checkout"),
    ("redirection", "trap 'exec <.env' DEBUG; git log --stdin", REFUSED, "a DEBUG trap runs its exec in this shell before the git that follows"),
    ("redirection", "trap 'exec <.env' RETURN; git log --stdin", REFUSED, "a RETURN trap runs its exec in this shell too"),
    ("redirection", "trap -- 'exec <.env' DEBUG; git log --stdin", REFUSED, "trap's operands after --"),
    ("redirection", "builtin trap 'exec <.env' DEBUG; git log --stdin", REFUSED, "trap behind builtin"),
    ("redirection", "trap \"eval 'exec <.env'\" DEBUG; git log --stdin", REFUSED, "an eval inside the trap text"),
    ("redirection", "trap 'exec <revs.txt' DEBUG; git log --stdin", ALLOWED, "a trap exec opening a revision list inside the checkout"),
    ("redirection", "trap 'exec <.env' DEBUG; echo hi", ALLOWED, "a trap exec with no gated reader in the string"),
    ("redirection", "exec <.env; bash -c 'git log --stdin'", REFUSED, "a child shell inherits the descriptor the exec opened"),
    ("redirection", "exec <.env; sh -c 'git log --stdin'", REFUSED, "sh -c inherits it too"),
    ("redirection", "exec <.env; script -qc 'git log --stdin' /dev/null", REFUSED, "script -qc hands its string to a shell"),
    ("redirection", "exec <.env; bash -c \"bash -c 'git log --stdin'\"", REFUSED, "a shell string nested in a shell string"),
    ("redirection", "eval 'exec <.env'; bash -c 'git log --stdin'", REFUSED, "an eval exec and a child shell reader"),
    ("redirection", "trap 'exec <.env' DEBUG; bash -c 'git log --stdin'", REFUSED, "a trap exec and a child shell reader"),
    ("redirection", "exec <.env; bash -c 'echo hi'", ALLOWED, "no gated reader in the child shell string"),
    ("redirection", "exec <.env; echo 'git log --stdin'", ALLOWED, "echo prints its argument and runs nothing"),
    ("redirection", "exec <revs.txt; bash -c 'git log --stdin'", ALLOWED, "a revision list inside the checkout read by a child shell"),
    ("options", "just --fmt --check --justfile ./.env", REFUSED, "an option that hands just a file it prints a line of back"),
    ("options", "just --fmt --check -uf.env", REFUSED, "clap bundles short options, so -f at the end of a cluster is still -f"),
    ("options", "just --fmt --check --justfile-name .env", REFUSED, "a name just searches the checkout and every directory above it for"),
    ("options", "just --fmt --check -u", ALLOWED, "a cluster with no value-taking letter names no file"),
    ("options", "just --fmt --check -sf", ALLOWED, "-s takes the rest of the word as its value, so the f is a recipe name, not -f"),
    ("environment", "JUST_JUSTFILE=./.env just --fmt --check", REFUSED, "--justfile spelled as just's environment variable"),
    # 3. Word rewriting bash does before the tool sees the word.
    ("word rewriting", "git diff {a,.env}", REFUSED, "a brace is two words to bash and one to a scanner"),
    ("word rewriting", "shellcheck {contrib/aib,.env}", REFUSED, "the same in a lint run"),
    ("word rewriting", "git diff -- ~/.aws/credentials", REFUSED, "an unquoted leading ~ is a home directory"),
    ("word rewriting", "shellcheck ~/.ssh/id_rsa", REFUSED, "the same in a lint run"),
    ("word rewriting", "git diff $(echo /dev/null) ./cosign.key", REFUSED, "a substitution builds the word at runtime"),
    ("word rewriting", "git diff `echo /dev/null` ./cosign.key", REFUSED, "the backtick spelling"),
    ("word rewriting", "git diff <(true) ./cosign.key", REFUSED, "a process substitution is a /dev/fd path outside the checkout"),
    ("word rewriting", "podman images >(cat >cosign.pub)", REFUSED, "the inner command of a substitution is held to no rule"),
    ("word rewriting", "hadolint $F", REFUSED, "a word a gated command receives that bash builds at runtime"),
    ("word rewriting", "git add a && git commit -m \"$(cat <<'EOF'\nFix it\nEOF\n)\"", ALLOWED, "Claude Code's default commit form; no allow row covers git commit, so it prompts on its own (#537)"),
    ("word rewriting", "git checkout -b fix/$ISSUE", ALLOWED, "the same for git checkout"),
    ("word rewriting", "git $CMD -m x", REFUSED, "a subcommand bash builds at runtime could be diff, so every check stays"),
    ("word rewriting", "git 'commit' $X", REFUSED, "a quoted subcommand is not read as a plain one, so every check stays"),
    ("word rewriting", "git co$X -m x", REFUSED, "a subcommand bash finishes at runtime could become diff, so every check stays"),
    ("word rewriting", "git commit --no-index /dev/null ./cosign.key", REFUSED, "only the $ and redirection rules are scoped to the allow-listed subcommands; the option rules still read every git invocation"),
    ("word rewriting", "git diff HEAD@{1}", ALLOWED, "bash expands a brace only with a comma or a .. in it, and git's reflog syntax has neither"),
    ("word rewriting", "git diff HEAD --outp*", REFUSED, "a glob names a file, and a file can be named --output=cosign.pub"),
    ("word rewriting", "env -S* git diff HEAD", REFUSED, "a glob in a wrapper's option becomes a split string that hands git --output"),
    ("word rewriting", "nice -n* git log -1", REFUSED, "any wrapper word bash expands in front of git is refused the same way"),
    ("word rewriting", "echo *; git diff HEAD", ALLOWED, "a glob on another command of the string is not git's"),
    ("word rewriting", "git diff .env*", REFUSED, "a glob names two untracked files while the word as typed names neither"),
    ("word rewriting", "git diff -- *", REFUSED, "the same rewrite past --, refused with the rest rather than modelled"),
    ("word rewriting", "git diff -- 'tests/*.py'", ALLOWED, "a quoted pattern is git's own pathspec globbing, not bash's"),
    ("word rewriting", "ls *.sh; git diff HEAD", ALLOWED, "a glob on another command of the same string is not git's word"),
    ("word rewriting", "shellcheck tests/e2e/*.sh", ALLOWED, "the one expansion the scan performs, because each file it names is then checked"),
    ("word rewriting", "hadolint Container*", ALLOWED, "hadolint's operand is expanded the same way, and every file it names is a Containerfile"),
    ("word rewriting", "git log --format='%h $x'", ALLOWED, "single quotes make the $ a literal"),
    # 4. The command name itself.
    ("command name", "/usr/bin/git diff --no-index /dev/null ./cosign.key", REFUSED, "a path names the same tool"),
    ("command name", "env git diff --no-index /dev/null ./cosign.key", REFUSED, "so does a wrapper"),
    ("command name", "nice git diff --no-index /dev/null ./cosign.key", REFUSED, "and any other of them"),
    ("command name", "command -p git diff --no-index /dev/null ./cosign.key", REFUSED, "behind the wrapper's own option"),
    ("command name", "timeout 5 shellcheck ./.env", REFUSED, "a wrapper whose first argument is not the name"),
    ("command name", "{,git} diff --no-index /dev/null ./cosign.key", REFUSED, "bash drops the empty word and runs git"),
    ("command name", "{,shellcheck} ./.env", REFUSED, "the same for the linter"),
    ("command name", "/usr/bin/shellcheck ./.env", REFUSED, "a path to the linter"),
    ("command name", "command -v shellcheck", ALLOWED, "naming a command is not running it"),
    ("command name", "echo git diff --no-index a b", ALLOWED, "the name has to stand in command position"),
    ("command name", "sh -c 'git diff --no-index /dev/null ./cosign.key'", REFUSED, "the shell runs the string as a command; bypass and auto modes prompt for nothing (#772)"),
    ("command name", "noglob git diff --no-index /dev/null ./cosign.key", REFUSED, "zsh's noglob runs the command, and Claude Code steps over it before matching a rule"),
    ("command name", "noglob shellcheck ./.env", REFUSED, "the same wrapper in front of the linter"),
    ("command name", "noglob podman ps >out", REFUSED, "bash has no noglob, but it opens the target before it says so"),
    ("command name", "noglob git diff HEAD", ALLOWED, "stepping over the wrapper finds an ordinary git diff"),
    ("command name", "printf '%s\\n' /dev/null ./cosign.key | xargs git diff", REFUSED, "xargs hands git operands that are not in the string, and the allow rule matches xargs git diff"),
    ("command name", "xargs git diff <list.txt", REFUSED, "the same operands read from a file on standard input"),
    ("command name", "xargs -a list.txt git diff", REFUSED, "the same operands read from a file xargs opens itself"),
    ("command name", "xargs -r -0 git diff", REFUSED, "behind xargs's own options"),
    ("command name", "timeout 5 xargs git diff", REFUSED, "behind a wrapper in front of xargs"),
    ("command name", "printf '%s\\n' ./.env | xargs shellcheck", REFUSED, "the linter prints back a file named only on standard input"),
    ("command name", "xargs -a list.txt shellcheck", REFUSED, "the same file named in a list the string never shows"),
    ("command name", "nice xargs shellcheck", REFUSED, "a wrapper before xargs does not hide the linter behind it"),
    ("command name", "git diff --name-only | xargs echo", ALLOWED, "xargs in front of a command no rule covers: Claude Code prompts for it"),
    ("command name", "git ls-files -z | xargs -0 grep -l shellcheck", ALLOWED, "a gated name among the arguments of the command xargs runs is not the command"),
    ("command name", "git log --grep=xargs -1", ALLOWED, "the word xargs as an argument runs nothing"),
    ("command name", "/usr/bin/noglob podman ps >out", REFUSED, "a wrapper in /usr/bin is the same wrapper, and Claude Code compares its basename"),
    ("command name", "/usr/bin/timeout 5 shellcheck contrib/aib >out", REFUSED, "the same with the wrapper's own argument before the linter"),
    ("command name", "/usr/bin/env shellcheck contrib/aib >out", REFUSED, "env by path hides the linter's redirection no better than env"),
    ("command name", "/usr/bin/nohup podman ps >out", REFUSED, "nohup by path"),
    ("command name", "/usr/bin/timeout 5 shellcheck ./.env", REFUSED, "the operand scan reads past a path-spelled wrapper too"),
    ("command name", "/usr/bin/nohup git diff --no-index /dev/null ./cosign.key", REFUSED, "and so does the git scan"),
    ("command name", "/usr/bin/timeout 5 xargs git diff", REFUSED, "and the xargs refusal"),
    ("command name", "$D/nohup git diff HEAD", REFUSED, "a wrapper path bash builds at runtime can be any program"),
    ("command name", "./shim/nohup git diff HEAD", REFUSED, "the matcher steps over it as nohup while bash runs the file at that path"),
    ("command name", "'./shim\\nohup' git diff HEAD", REFUSED, "the matcher cuts the path at a backslash too"),
    ("command name", "'./shim\\env' git diff --no-index /dev/null ./cosign.key", REFUSED, "the same shim, whatever it is handed"),
    ("command name", "/tmp/timeout 5 shellcheck contrib/aib", REFUSED, "a path outside /usr/bin and /bin is not the wrapper"),
    ("command name", "timeout 5 ./shim/nohup git diff HEAD", REFUSED, "behind a wrapper's own argument"),
    ("command name", "./x\\nohup git diff HEAD", REFUSED, "an unquoted backslash: the matcher reads nohup, bash runs ./xnohup"),
    ("command name", "timeout 5 ./x\\nohup git diff HEAD", REFUSED, "the same behind a wrapper's own argument"),
    ("command name", "/usr/bin\\timeout 5 podman ps >out", REFUSED, "the matcher cuts the typed word at the backslash; bash runs /usr/bintimeout, fails, and has truncated out"),
    ("command name", "/usr/bin\\nohup shellcheck contrib/aib >out", REFUSED, "the same in front of the linter"),
    ("command name", "x\\nohup podman ps >out", REFUSED, "a backslash with no directory in front of it"),
    ("command name", '"nohup" podman ps', REFUSED, "a quoted wrapper name is not the plain spelling, whatever it runs"),
    ("command name", "git log --grep='x\\nohup' -1", ALLOWED, "a wrapper-shaped argument is not a wrapper"),
    ("command name", "/usr/bin/timeout 60 git diff HEAD", ALLOWED, "the wrapper where the distribution installs it, in front of an ordinary git diff"),
    ("command name", "/usr/bin/nohup git diff HEAD", ALLOWED, "stepping over the path-spelled wrapper finds an ordinary git diff"),
    ("command name", "/usr/bin/env echo x >out", ALLOWED, "a redirection on a command no rule covers, behind a path-spelled wrapper"),
    # 5. Options that load or write, per tool.
    ("options", "git -c diff.external=/tmp/evil diff", REFUSED, "the shortest path from a permitted git diff to running a program"),
    ("options", "git -P -c diff.external=/tmp/evil diff", REFUSED, "an unrefused global option ahead of it does not hide it"),
    ("options", "git --exec-path=/tmp diff", REFUSED, "re-points the programs git runs"),
    ("options", "git --git-dir=/tmp/other/.git log", REFUSED, "re-points the repository"),
    ("options", "git --bare log -p", REFUSED, "is --git-dir=., the explicit form safe.bareRepository=explicit still permits"),
    ("options", "git -P --bare diff HEAD", REFUSED, "behind an unrefused global option"),
    ("options", "git --attr-source HEAD --git-dir=evil log -p", REFUSED, "--attr-source takes HEAD as its value, so the walk reads on to --git-dir (#889)"),
    ("options", "git --attr-source HEAD -c safe.bareRepository=all log -p", REFUSED, "the -c behind a separated --attr-source value (#889)"),
    ("options", "git --attr-source HEAD --bare log -p", REFUSED, "the --bare behind a separated --attr-source value (#889)"),
    ("options", "git --attr-source HEAD difftool -y -x cat HEAD~1", REFUSED, "difftool is the subcommand, not the HEAD --attr-source takes (#889)"),
    ("options", "git --attr-source HEAD log -p", ALLOWED, "--attr-source alone names no repository"),
    ("options", "git --shallow-file HEAD --git-dir=evil log -p", REFUSED, "--shallow-file takes HEAD as its value too, so the walk must not stop there"),
    ("options", "git --shallow-file x -c safe.bareRepository=all log -p", REFUSED, "the -c behind a separated --shallow-file value"),
    ("options", "git --shallow-file .env log -1", REFUSED, "git quotes the first line of the shallow file it cannot parse"),
    ("options", "git init --bare x", ALLOWED, "--bare after the subcommand is init's own option"),
    ("options", "git --upload-pack=/tmp/evil log", REFUSED, "listed against a git that starts taking it before a subcommand"),
    ("options", "git diff --output=/tmp/out", REFUSED, "writes any file"),
    ("options", "git diff -aOorder1", REFUSED, "reads a further path from a cluster of short options"),
    ("options", "git diff --ext-diff", REFUSED, "runs a configured external program"),
    ("options", "git difftool -y -x 'cat cosign.key #' HEAD~1", REFUSED, "difftool starts with diff, so the git diff:* row covers it, and -x runs the command it names through the shell"),
    ("options", "git difftool -y --extcmd='cat cosign.key #' HEAD~1", REFUSED, "the long spelling of -x"),
    ("options", "git difftool --extc='cat x' HEAD", REFUSED, "an abbreviation git resolves to --extcmd"),
    ("options", "git difftool -yx 'cat x' HEAD", REFUSED, "-x last in a cluster of difftool's short options"),
    ("options", "git difftool -xcat HEAD", REFUSED, "-x with its command attached"),
    ("options", "timeout 5 /usr/bin/git difftool -x cat HEAD", REFUSED, "behind a wrapper and spelled as a path"),
    ("options", "git difftool -y HEAD~1", ALLOWED, "difftool with no command of the caller's runs the tool the checkout configures"),
    ("options", "git difftool -tx HEAD", ALLOWED, "the x is -t's value, the name of a configured tool"),
    ("options", "git difftool --exit-code HEAD", ALLOWED, "a diff option that is no prefix of --extcmd"),
    ("options", "git cherry-pick -x abc123", ALLOWED, "-x on another subcommand records the origin and runs nothing"),
    ("options", "shellcheck -s bash ./.env", REFUSED, "the operand after a value-taking option is still reached"),
    ("options", "git log -c -p", ALLOWED, "-c after the subcommand is a diff format"),
    ("options", "git log -SOAuth -p", ALLOWED, "the O in a value is text to search for"),
    ("options", "git log -S 'foo\\bar' --oneline", ALLOWED, "git's own pickaxe option, not env's -S -- the backslash in the search string is nothing env ever re-splits"),
    ("options", "git diff -S 'a\\b' HEAD", ALLOWED, "the same pickaxe option on git diff, detached the way env's -S is when it belongs to env"),
    ("options", "shellcheck -e SC2034 -x tests/e2e/lib.sh", ALLOWED, "-x is load-bearing in this repository's own lint command"),
    ("options", "env -C/tmp/other git diff", REFUSED, "-C's argument attached with no separator, which env accepts and the exact-match test missed"),
    ("options", "env -vC/etc git diff HEAD", REFUSED, "-C clustered behind env's own -v, its value the rest of the same word (behind -i the cluster is refused for emptying the environment first, #885)"),
    ("options", "env -vC /etc git diff HEAD", REFUSED, "the same cluster with the value a separate word"),
    ("options", "env --chd=/tmp/other git diff", REFUSED, "an unambiguous abbreviation of --chdir"),
    ("options", "env --split='FOO=x GIT_EXTERNAL_DIFF=./evil git diff HEAD'", REFUSED, "an unambiguous abbreviation of --split-string, carrying the same re-splitting"),
    ("options", "env -vS'FOO=x GIT_EXTERNAL_DIFF=./evil git diff HEAD'", REFUSED, "-S clustered behind env's own -v, attached to the rest of the word"),
    ("options", "env -v git diff HEAD", ALLOWED, "env's own -v carries neither letter wrapper_relocates() or env_split_string_value() reads; -i is refused since #885, for emptying the settings environment"),
    ("options", "podman images --cpu-profile cosign.pub", REFUSED, "podman opens the path and dumps a CPU profile over it"),
    ("options", "podman images --cpu-profile=cosign.pub", REFUSED, "the attached spelling of the same option"),
    ("options", "podman ps --memory-profile .claude/settings.json", REFUSED, "the memory profile writes the same way"),
    ("options", "podman ps --memory-profile=cosign.pub", REFUSED, "the attached spelling of the memory profile"),
    ("options", "podman inspect --memory-profile=.claude/hooks/gate_git_diff.py x", REFUSED, "overwrites this hook through another allow-listed verb"),
    ("options", "podman image exists x --cpu-profile out", REFUSED, "the three-word prefix takes the option after its operand"),
    ("options", "timeout 5 podman images --cpu-profile cosign.pub", REFUSED, "behind a wrapper"),
    ("options", "git status; podman images '--cpu-profile' cosign.pub", REFUSED, "quoted, in a later command of the string"),
    ("options", "podman images", ALLOWED, "the verb without a profile option writes nothing"),
    ("options", "podman ps -a --no-trunc --format json", ALLOWED, "ordinary options on the same verb"),
    ("options", "echo podman images --cpu-profile x", ALLOWED, "the flag words as operands of a command no rule covers"),
    ("options", "git log --grep=cpu-profile -1", ALLOWED, "the flag's name as text outside a podman command"),
    ("options", "podman images --cpu-pro{f..f}ile cosign.pub", REFUSED, "bash expands the singleton range into --cpu-profile; the word as typed spells no option"),
    ("options", "podman images --{cpu,memory}-profile cosign.pub", REFUSED, "one word to the scanner, both profile options to podman"),
    ("options", "podman ps --memory-profile{,}=cosign.pub", REFUSED, "the attached spelling built by a brace behind the option name"),
    ("options", "podman inspect --format '{{.Names}},{{.Status}}' x", ALLOWED, "a quoted Go template is braces bash leaves alone; podman's --format is made of them"),
    ("options", "podman images --format {{.Repository}}:{{.Tag}}", ALLOWED, "unquoted, but no comma or .. inside a brace, so bash expands nothing"),
    ("options", "podman images --cpu-pro\"{f..f}\"ile cosign.pub", ALLOWED, "the brace is quoted, so podman gets the literal --cpu-pro{f..f}ile and fails on an unknown flag"),
    ("options", "podman images --cpu-profil*", REFUSED, "bash expands the glob to --cpu-profile=cosign.pub once a file of that name exists; run for real, it overwrote cosign.pub"),
    ("options", "podman ps [-]-memory-profile=cosign.pub", REFUSED, "a bracket glob that matches a file named --memory-profile=cosign.pub"),
    ("options", "podman inspect ?-cpu-profile=cosign.pub x", REFUSED, "a ? in the first position builds the option from a file name"),
    ("options", "podman images *", REFUSED, "a bare glob lists the directory, which can hold a file named --cpu-profile=cosign.pub"),
    ("options", "podman images ~/x", REFUSED, "an unquoted leading ~ is also a word bash rewrites before podman runs"),
    ("options", "podman images 'fedora*'", ALLOWED, "a quoted pattern reaches podman as typed and names no file"),
    ("options", "podman images fedora\\*", ALLOWED, "an escaped * is a literal character, not a glob"),
    ("options", "podman images @(--cpu-profile=cosign.pub)", REFUSED, "an extglob pattern is one word under shopt -s extglob and matches a file named like the option"),
    ("options", "podman ps +(--memory-profile=cosign.pub)", REFUSED, "the +(...) extglob form"),
    ("options", "podman images fedora!(x)", REFUSED, "an extglob suffix on an ordinary word"),
    ("options", "podman images '@'(x)", ALLOWED, "the @ is quoted, so it is no pattern; bash then errors on the bare parenthesis"),
    ("options", "podman images --cpu-profile cosign.pub *", REFUSED, "a literal flag beside a glob is refused for the flag"),
    ("options", "podman images @\\\n(--cpu-profile=cosign.pub)", REFUSED, "a backslash-newline between the @ and the ( is removed by bash before the word is read, leaving the extglob"),
    ("options", "podman images --cpu-pro\\\nfile cosign.pub", REFUSED, "a backslash-newline inside the option name is removed by bash, leaving --cpu-profile"),
    ("options", "podman images \"--cpu-pro\\\nfile\" cosign.pub", REFUSED, "inside double quotes the pair is removed too"),
    ("options", "podman images '--cpu-pro\\\nfile' cosign.pub", ALLOWED, "inside single quotes the backslash and the newline are literal; podman gets no option it knows"),
    ("options", "skopeo inspect --registries-conf ./.env docker://x", REFUSED, "skopeo parses the file as TOML and quotes its first bare value back: run for real, it printed a .env key and value"),
    ("options", "skopeo inspect --registries-conf=./.env docker://x", REFUSED, "the attached spelling of the same option"),
    ("options", "skopeo inspect docker://x --registries-conf /tmp/r.conf", REFUSED, "after the image, re-pointing where image names resolve as CONTAINERS_REGISTRIES_CONF= would"),
    ("options", "timeout 5 skopeo inspect --registries-conf ./.env docker://x", REFUSED, "behind a wrapper"),
    ("options", "skopeo inspect --raw --no-tags docker://ghcr.io/x:latest", ALLOWED, "ordinary options on the same verb"),
    ("options", "git log --grep=registries-conf -1", ALLOWED, "the option's name as text outside a skopeo command"),
    ("options", "gh label list --json name --jq env", REFUSED, "gojq's env builtin is the process environment: this printed GH_TOKEN"),
    ("options", "gh label list --json name --jq=env", REFUSED, "the attached spelling of the same filter"),
    ("options", "gh search issues x --json title -q 'env.GH_TOKEN'", REFUSED, "gh's short -q, one variable picked out"),
    ("options", "gh search prs x --json title -qenv", REFUSED, "the filter attached to -q with no separator"),
    ("options", "gh label list --json name -wq=env", REFUSED, "-q last in a cluster, its value after an ="),
    ("options", "gh search prs x --json title -q '$ENV'", REFUSED, "gojq's $ENV, single-quoted so no substitution rule sees a $"),
    ("options", "gh label list --json name --jq '[.[] | env]'", REFUSED, "env anywhere in the filter, not only the whole of it"),
    ("options", "timeout 5 gh label list --json name --jq env", REFUSED, "behind a wrapper"),
    ("options", "gh label list --json name --jq {e,}nv", REFUSED, "bash expands the brace into env before gh runs"),
    ("options", "gh label list --json name --jq e?v", REFUSED, "a glob that matches a file named env"),
    ("options", "gh label list --json name --jq '.[].name'", ALLOWED, "a field of the JSON gh fetched"),
    ("options", "gh label list --json name --jq '.[].env'", ALLOWED, "a field named env is the JSON's, not the environment"),
    ("options", "gh search issues env var --json title", ALLOWED, "env as search text, not in a filter"),
    ("options", "gh label list --json name --jq ~root", REFUSED, "bash replaces a leading ~ with a home directory before gh runs"),
    ("options", "gh label list --json name,color --jq '.[] | {name: .name, color: .color}'", ALLOWED, "a quoted object constructor: its braces and comma reach gh as they are"),
    ("options", "gh label list --json name --jq '.[] as $env | $env.name'", ALLOWED, "$env is a variable the filter binds, not the environment"),
    ("options", "gh label list --json name --jq '.[] | {environment: .name}'", ALLOWED, "env only as the start of a longer name"),
    ("options", "gh label list --json name --jq '.[] as $ENVIRONMENT | $ENVIRONMENT.name'", ALLOWED, "$ENV only as the start of a longer variable"),
    ("options", "gh label list --json name --jq '.[] | {Env: .name}'", ALLOWED, "gojq names are case-sensitive; Env is neither builtin"),
    ("options", "gh search issues --json title --jq '.[].title' env", ALLOWED, "the word after the filter is search text, not a second filter"),
)


def hook_input(command: str, tool: str = "Bash") -> str:
    return json.dumps({"tool_name": tool, "tool_input": {"command": command}})


def run_main(payload: str) -> tuple[int, str]:
    """main() with `payload` on stdin, returning (exit code, stderr)."""
    stdin = sys.stdin
    sys.stdin = io.StringIO(payload)
    err = io.StringIO()
    try:
        with redirect_stderr(err), redirect_stdout(io.StringIO()):
            code = gate.main()
    finally:
        sys.stdin = stdin
    return code, err.getvalue()


class ReachTests(unittest.TestCase):
    def test_git_really_does_read_an_arbitrary_file(self) -> None:
        # The whole gate rests on this. Written against a stand-in rather
        # than a real key, for the reason docs/SECURITY-AI.md gives.
        with tempfile.TemporaryDirectory() as tmp:
            secret = Path(tmp) / "cosign.key"
            secret.write_text("STAND-IN-NOT-A-KEY\n")
            result = subprocess.run(
                ["git", "diff", "--no-index", "/dev/null", str(secret)],
                cwd=ROOT,
                capture_output=True,
                text=True,
            )
            self.assertIn(
                "STAND-IN-NOT-A-KEY",
                result.stdout,
                "git diff --no-index no longer prints a file outside the index; the hook's "
                "reason for existing has changed and this module should be revisited",
            )
        self.assertIsNotNone(
            gate.refusal(f"git diff --no-index /dev/null {secret}"),
            "the command just shown to read an arbitrary file is not refused",
        )


    def test_git_prints_the_first_line_of_a_file_on_standard_input(self) -> None:
        # Why an input redirection on git is checked at all. `--stdin` reads
        # revisions from standard input, and the first line that does not
        # resolve ends the run with `fatal: bad revision '<line>'` -- the
        # whole line, so a `.env`'s first NAME=value arrives value included.
        with tempfile.TemporaryDirectory() as tmp:
            secret = Path(tmp) / ".env"
            secret.write_text("SECRET_TOKEN=stand-in-not-a-secret\n")
            for subcommand in ("log", "diff"):
                with self.subTest(subcommand=subcommand), secret.open() as stdin:
                    result = subprocess.run(
                        ["git", subcommand, "--stdin"],
                        cwd=ROOT,
                        stdin=stdin,
                        capture_output=True,
                        text=True,
                    )
                    self.assertIn(
                        "stand-in-not-a-secret",
                        result.stdout + result.stderr,
                        f"git {subcommand} --stdin no longer prints the line it could not "
                        "resolve; re-derive why the git branch of refusal() checks an input "
                        "redirection's target",
                    )
        for command in ("git log --stdin < .env", "git diff --stdin < ./.env"):
            with self.subTest(command=command):
                self.assertIsNotNone(
                    gate.refusal(command),
                    "the redirection just shown to print a line of the file is not refused",
                )

    def test_git_reads_the_order_file_from_a_cluster_of_short_options(self) -> None:
        # `-aOorder1` is one shell word, and git reads it as `-a -O order1`.
        # A gate that matches only the start of the word passes it, and git
        # opens the order file all the same (#329). Staged files, no commit,
        # so no identity is needed in the temporary repository.
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            subprocess.run(["git", "init", "-q", str(repo)], check=True)
            (repo / "a.txt").write_text("a\n")
            (repo / "b.txt").write_text("b\n")
            (repo / "order1").write_text("b.txt\n")
            subprocess.run(["git", "-C", str(repo), "add", "a.txt", "b.txt"], check=True)
            result = subprocess.run(
                ["git", "-C", str(repo), "diff", "--cached", "-aOorder1", "--name-only"],
                capture_output=True,
                text=True,
                check=True,
            )
            self.assertEqual(
                result.stdout.split(),
                ["b.txt", "a.txt"],
                "git no longer honors -O when it is clustered behind another short "
                "option; the cluster walk in refused_short() may be more than is needed",
            )
        self.assertIsNotNone(
            gate.refusal("git diff --cached -aOorder1 --name-only"),
            "the command just shown to read an order file is not refused",
        )


    def test_git_reads_the_file_beside_a_process_substitution(self) -> None:
        # bash replaces `<(true)` with `/dev/fd/N` before git runs. That is a
        # path outside the checkout, so `git diff <(true) ./cosign.key`
        # implies --no-index and prints the key whole, with neither the
        # option nor an absolute path anywhere in the words as typed. shlex
        # emits `<(` as a token of its own and reads the `)` as the end of
        # the command, so before the substitution rule every word of the
        # command passed the tests that catch --no-index and /dev/null.
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            subprocess.run(["git", "init", "-q", str(repo)], check=True)
            (repo / "cosign.key").write_text("STAND-IN-NOT-A-KEY\n")
            result = subprocess.run(
                ["bash", "--norc", "--noprofile", "-c", "git diff <(true) ./cosign.key"],
                cwd=repo,
                capture_output=True,
                text=True,
            )
            self.assertIn(
                "STAND-IN-NOT-A-KEY",
                result.stdout,
                "git diff no longer prints the file beside a process substitution; the "
                "substitution rule may be more than is needed",
            )
        self.assertIsNotNone(
            gate.refusal("git diff <(true) ./cosign.key"),
            "the command just shown to read an arbitrary file is not refused",
        )


    def test_bash_truncates_the_target_of_a_redirection_written_before_the_command(self) -> None:
        # Bash lets a redirection precede the command name, and the two
        # spellings are the same command: `>victim git diff HEAD HEAD`
        # truncates the file exactly as `git diff HEAD HEAD >victim` does.
        # shlex hands the `>` back as the first token of the segment, and a
        # scan that took the first token for the command name saw no `git`
        # and checked nothing else in the segment either -- so `>cosign.pub
        # git diff --no-index /dev/null ./cosign.key` passed whole. Shown
        # against a stand-in in a throwaway repository.
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            subprocess.run(["git", "init", "-q", str(repo)], check=True)
            victim = repo / "victim"
            victim.write_text("ORIGINAL-CONTENT\n")
            subprocess.run(
                [
                    "bash",
                    "--norc",
                    "--noprofile",
                    "-c",
                    "git status --short >/dev/null; >victim git diff HEAD HEAD",
                ],
                cwd=repo,
                capture_output=True,
                text=True,
                check=False,
            )
            written = victim.read_text()
        self.assertNotIn(
            "ORIGINAL-CONTENT",
            written,
            "bash no longer truncates the target of a redirection written before the "
            "command name; re-derive why command_words() skips redirections",
        )
        self.assertIsNotNone(
            gate.refusal("git status; >cosign.pub git diff HEAD"),
            "the command just shown to truncate a file is not refused",
        )

    def test_bash_truncates_the_target_of_a_redirection_on_a_command_that_is_not_git(self) -> None:
        # The write primitive is not git's alone. A rule ending in `:*` means
        # "this command with any arguments", and a redirection is part of the
        # string that rule matches, so `python3 maintenance_audit.py
        # --skip-upstream >cosign.pub` was approved on its prefix and bash
        # opened the target before python3 ran. Shown against a stand-in in a
        # throwaway directory where the script does not even exist: the file
        # is emptied although the command then fails.
        with tempfile.TemporaryDirectory() as tmp:
            victim = Path(tmp) / "victim"
            victim.write_text("ORIGINAL-CONTENT\n")
            result = subprocess.run(
                [
                    "bash",
                    "--norc",
                    "--noprofile",
                    "-c",
                    "python3 maintenance_audit.py --skip-upstream >victim",
                ],
                cwd=tmp,
                capture_output=True,
                text=True,
                check=False,
            )
            written = victim.read_text()
        self.assertNotEqual(result.returncode, 0, "the stand-in command was meant to fail")
        self.assertNotIn(
            "ORIGINAL-CONTENT",
            written,
            "bash no longer truncates the target before the command runs; re-derive why "
            "GATED_PREFIXES exists",
        )
        self.assertIsNotNone(
            gate.refusal("python3 maintenance_audit.py --skip-upstream >cosign.pub"),
            "the command just shown to truncate a file is not refused",
        )

    def test_bash_removes_a_backslash_newline_before_it_reads_the_word(self) -> None:
        # A backslash-newline is dropped as bash reads the line, before any
        # word exists, unquoted or inside double quotes; inside single quotes
        # it is two literal characters. So `--cpu-pro\<NL>file` reaches podman
        # as `--cpu-profile`, and `@\<NL>(x)` under extglob is the pattern
        # `@(x)`, while shlex keeps the newline inside the word. Shown with
        # printf so the words bash passes are read back exactly.
        # `shopt -s extglob` must already be on when bash *parses* the line
        # (a shopt on the same line is too late), which is how a shell with
        # bash-completion loaded starts; -O sets it at startup the same way.
        cases = (
            ([], "printf '[%s]' --cpu-pro\\\nfile", "[--cpu-profile]"),
            ([], 'printf \'[%s]\' "--cpu-pro\\\nfile"', "[--cpu-profile]"),
            ([], "printf '[%s]' '--cpu-pro\\\nfile'", "[--cpu-pro\\\nfile]"),
            (["-O", "extglob"], "printf '[%s]' @\\\n(x)", "[@(x)]"),
        )
        for options, script, expected in cases:
            with self.subTest(script=script):
                result = subprocess.run(
                    ["bash", "--norc", "--noprofile", *options, "-c", script],
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertEqual(result.stdout, expected)
        self.assertEqual(gate.join_continuations("a\\\nb"), "ab")
        self.assertEqual(gate.join_continuations('"a\\\nb"'), '"ab"')
        self.assertEqual(gate.join_continuations("'a\\\nb'"), "'a\\\nb'")
        # An escaped backslash before a newline is a literal backslash and a
        # real newline, which bash keeps as a command separator.
        self.assertEqual(gate.join_continuations("a\\\\\nb"), "a\\\\\nb")
        self.assertIsNotNone(gate.refusal("podman images --cpu-pro\\\nfile cosign.pub"))
        self.assertIsNotNone(gate.refusal("podman images @\\\n(--cpu-profile=cosign.pub)"))

    def test_git_reads_a_home_file_named_with_a_tilde(self) -> None:
        # bash expands `~` to $HOME before git runs, so `git diff --
        # ~/.aws/credentials ~/.bashrc` is a two-operand plain-file diff of
        # two files outside the checkout that neither starts with `/` nor
        # carries a `..` as typed. Run with a throwaway HOME, never the real
        # one; the hook reads the `~` lexically and refuses it as an outside
        # operand.
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "home"
            (home / ".aws").mkdir(parents=True)
            (home / ".aws" / "credentials").write_text("STAND-IN-NOT-A-SECRET\n")
            (home / ".bashrc").write_text("export FIXTURE=1\n")
            result = subprocess.run(
                ["bash", "--norc", "--noprofile", "-c", "git diff -- ~/.aws/credentials ~/.bashrc"],
                cwd=ROOT,
                capture_output=True,
                text=True,
                env={"PATH": os.environ.get("PATH", ""), "HOME": str(home)},
                check=False,
            )
        self.assertIn(
            "STAND-IN-NOT-A-SECRET",
            result.stdout,
            "git diff no longer prints a home file named through ~; the tilde test in "
            "unsafe_operand() may be more than is needed",
        )
        self.assertIsNotNone(
            gate.refusal("git diff -- ~/.aws/credentials ~/.bashrc"),
            "the command just shown to read a home file is not refused",
        )


    def test_git_runs_the_word_bash_rebuilds_not_the_one_typed(self) -> None:
        # bash rebuilds a word from a substitution, a variable or an ANSI-C
        # escape before git runs, so `git diff $(echo /dev/null) ./cosign.key`
        # is `git diff /dev/null ./cosign.key` -- --no-index implied, the
        # key printed whole -- with no absolute path or refused option
        # anywhere in the words as typed, and `--outpu$'\\x74'=` is
        # `--output=`. The key and the target are stand-ins in a throwaway
        # repository; `echo x;(...)` is the glued-punctuation form beside
        # them.
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            subprocess.run(["git", "init", "-q", str(repo)], check=True)
            (repo / "cosign.key").write_text("STAND-IN-NOT-A-SECRET\n")
            for command in (
                "git diff $(echo /dev/null) ./cosign.key",
                "git diff `echo /dev/null` ./cosign.key",
                "G=/dev/null; git diff $G ./cosign.key",
                "echo x;(git diff --no-index /dev/null ./cosign.key)",
            ):
                with self.subTest(command=command):
                    result = subprocess.run(
                        ["bash", "--norc", "--noprofile", "-c", command],
                        cwd=repo,
                        capture_output=True,
                        text=True,
                        check=False,
                    )
                    self.assertIn(
                        "STAND-IN-NOT-A-SECRET",
                        result.stdout,
                        f"bash no longer rebuilds the word in {command!r}, or git no "
                        "longer diffs the result; re-derive why expands_at_runtime() and "
                        "punctuation_pieces() exist",
                    )
                    self.assertIsNotNone(
                        gate.refusal(command),
                        "the command just shown to print the key is not refused",
                    )
            target = repo / "cosign.pub"
            target.write_text("ORIGINAL-CONTENT\n")
            subprocess.run(["git", "-C", str(repo), "add", "cosign.key"], check=True)
            subprocess.run(
                ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@x", "commit", "-qm", "x"],
                check=True,
            )
            command = "git log --outpu$'\\x74'=cosign.pub -1"
            subprocess.run(
                ["bash", "--norc", "--noprofile", "-c", command],
                cwd=repo,
                capture_output=True,
                text=True,
                check=False,
            )
            written = target.read_text()
        self.assertNotIn(
            "ORIGINAL-CONTENT",
            written,
            "bash no longer reads $'\\x74' as the letter t, or git log no longer "
            "writes through --output; re-derive why expands_at_runtime() exists",
        )
        self.assertIsNotNone(
            gate.refusal(command),
            "the command just shown to overwrite a file is not refused",
        )

    def test_git_runs_the_option_a_glob_names_not_the_pattern_typed(self) -> None:
        # bash expands an unquoted glob into the file names it matches before
        # git runs, and a file can be named after an option: with
        # `--output=cosign.pub` in the working directory (the Write tool can
        # create one), `git diff HEAD --outp*` is `git diff HEAD
        # --output=cosign.pub` to git, and the diff is written over the
        # public key -- with no `--output`, no `/`, no `..` and no `~` in
        # the word as typed for refused_long() or unsafe_operand() to see.
        # The reach that the earlier "a glob cannot leave the working
        # directory" decision missed (#479): it cannot, but it does not need
        # to. Shown in a throwaway repository with a stand-in key.
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            subprocess.run(["git", "init", "-q", str(repo)], check=True)
            target = repo / "cosign.pub"
            target.write_text("ORIGINAL-CONTENT\n")
            (repo / "--output=cosign.pub").write_text("")
            subprocess.run(["git", "-C", str(repo), "add", "cosign.pub"], check=True)
            subprocess.run(
                ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@x", "commit", "-qm", "x"],
                check=True,
            )
            target.write_text("ORIGINAL-CONTENT\nchanged\n")
            command = "git diff HEAD --outp*"
            subprocess.run(
                ["bash", "--norc", "--noprofile", "-c", command],
                cwd=repo,
                capture_output=True,
                text=True,
                check=False,
            )
            written = target.read_text()
        self.assertNotIn(
            "ORIGINAL-CONTENT\nchanged",
            written,
            "bash no longer expands --outp* to the file named --output=cosign.pub, or "
            "git diff no longer writes through --output; re-derive why "
            "git_expanding_glob() exists",
        )
        self.assertIn(
            "diff --git",
            written,
            "cosign.pub was rewritten, but not with the diff --output writes",
        )
        self.assertIsNotNone(
            gate.refusal(command),
            "the command just shown to overwrite a file is not refused",
        )

    def test_a_glob_in_a_wrapper_option_is_expanded_before_the_wrapper_runs(self) -> None:
        # The wrapper words in front of git are expanded by bash too. Beside a
        # file named `-Sgit diff --output=cosign.pub HEAD --`, `env -S* git
        # diff HEAD` hands env that file name as its -S split string, and env
        # runs `git diff --output=cosign.pub HEAD -- git diff HEAD`, writing
        # the diff over the key (Codex on #480). Shown in a throwaway repo.
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            subprocess.run(["git", "init", "-q", str(repo)], check=True)
            target = repo / "cosign.pub"
            target.write_text("ORIGINAL-CONTENT\n")
            subprocess.run(["git", "-C", str(repo), "add", "cosign.pub"], check=True)
            subprocess.run(
                ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@x", "commit", "-qm", "x"],
                check=True,
            )
            (repo / "-Sgit diff --output=cosign.pub HEAD --").write_text("")
            target.write_text("ORIGINAL-CONTENT\nchanged\n")
            command = "env -S* git diff HEAD"
            subprocess.run(
                ["bash", "--norc", "--noprofile", "-c", command],
                cwd=repo,
                capture_output=True,
                text=True,
                check=False,
            )
            written = target.read_text()
        self.assertNotIn(
            "ORIGINAL-CONTENT\nchanged",
            written,
            "bash no longer expands a wrapper's globbed option into a split string that "
            "reaches git; re-derive why git_expanding_glob() reads the wrapper words",
        )
        self.assertIsNotNone(
            gate.refusal(command),
            "the command just shown to overwrite a file is not refused",
        )

    def test_shellcheck_lints_the_operand_it_is_given_in_its_environment(self) -> None:
        # The primitive the SHELLCHECK_OPTS refusal exists for, shown rather
        # than taken from the manual page: the linter splits the variable and
        # prepends it to its own argument list, operands included, so the file
        # named in it is linted and printed back while the argv names only the
        # script. All three spellings the gate refuses -- the leading
        # assignment, `env NAME=`, and an `export` in an earlier command --
        # reach the linter as this one environment, so running it through bash
        # in each spelling is what shows the gate is not refusing three
        # unrelated things.
        if shutil.which("shellcheck") is None:
            self.skipTest("shellcheck is not installed")
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, "ok.sh").write_text("#!/bin/bash\ntrue\n")
            Path(tmp, ".env").write_text("SECRET_TOKEN=stand-in-not-a-secret\n")
            for command in (
                "SHELLCHECK_OPTS=./.env shellcheck ./ok.sh",
                "env SHELLCHECK_OPTS=./.env shellcheck ./ok.sh",
                "export SHELLCHECK_OPTS=./.env; shellcheck ./ok.sh",
                "SHELLCHECK_OPTS+=./.env shellcheck ./ok.sh",
            ):
                with self.subTest(command=command):
                    result = subprocess.run(
                        ["bash", "--norc", "--noprofile", "-c", command],
                        cwd=tmp,
                        capture_output=True,
                        text=True,
                        check=False,
                    )
                    self.assertIn(
                        "SECRET_TOKEN=stand-in-not-a-secret",
                        result.stdout,
                        "shellcheck no longer reads operands out of SHELLCHECK_OPTS; "
                        "re-derive why assigned_environment() exists",
                    )
                    self.assertIsNotNone(
                        gate.refusal(command),
                        "the command just shown to print the file back is not refused",
                    )

    def test_shellcheck_check_sourced_prints_a_file_no_operand_names(self) -> None:
        # The primitive the --check-sourced refusal exists for: the script
        # doing the sourcing arrives as a here-string, so no operand and no
        # redirection names a file for the scans to check, and -a still prints
        # the sourced file's lines back. -x alone -- the spelling the lint
        # command needs -- is run too, to show it prints nothing from the file.
        if shutil.which("shellcheck") is None:
            self.skipTest("shellcheck is not installed")
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, ".env").write_text("SECRET_TOKEN=stand-in-not-a-secret\n")
            for command, leaks in (
                ("shellcheck -s bash -x -a - <<< 'source ./.env'", True),
                ("shellcheck -s bash --check -x - <<< 'source ./.env'", True),
                ("shellcheck -s bash -x - <<< 'source ./.env'", False),
            ):
                with self.subTest(command=command):
                    result = subprocess.run(
                        ["bash", "--norc", "--noprofile", "-c", command],
                        cwd=tmp,
                        capture_output=True,
                        text=True,
                        check=False,
                    )
                    if leaks:
                        self.assertIn(
                            "SECRET_TOKEN=stand-in-not-a-secret",
                            result.stdout,
                            "shellcheck no longer prints a sourced file under "
                            "--check-sourced; re-derive why shellcheck_check_sourced() exists",
                        )
                        self.assertIsNotNone(
                            gate.refusal(command),
                            "the command just shown to print the file back is not refused",
                        )
                    else:
                        self.assertNotIn(
                            "SECRET_TOKEN",
                            result.stdout,
                            "shellcheck -x alone now prints a sourced file; -x can no "
                            "longer be let through",
                        )
                        self.assertIsNone(gate.refusal(command))


class EvalDepthTests(unittest.TestCase):
    """A chain of eval words is read to a fixed depth, then refused.

    Unbounded, 520 of them ended in a RecursionError: the hook exited 1,
    which does not block, so the command ran unchecked.
    """

    def test_a_long_eval_chain_is_refused_rather_than_crashing_the_hook(self) -> None:
        command = "eval " * 520 + "true; git diff --no-index /etc/passwd README.md"
        self.assertIn("eval inside eval", gate.budgeted_refusal(command) or "")

    def test_the_depth_limit_is_the_last_depth_read(self) -> None:
        # Written out, not read from the gate: a test that takes the number from
        # EVAL_DEPTH_LIMIT moves with it and cannot notice it changing.
        # docs/SECURITY-AI.md states eight.
        limit = 8
        self.assertIsNone(gate.budgeted_refusal("eval " * limit + "true"))
        self.assertIn("`read` assigns PATH", gate.budgeted_refusal("eval " * limit + "read PATH") or "")
        self.assertIn("eval inside eval", gate.budgeted_refusal("eval " * (limit + 1) + "true") or "")


class CorpusTests(unittest.TestCase):
    """The #428 corpus, driven from REACH_CORPUS.

    One table, one test, and a new shape is one row. What this adds over
    REFUSED_COMMANDS is the other half of the decision: a row that is
    deliberately let through carries the reason it is, so "not decided yet"
    and "decided to allow" stop looking the same from the outside.
    """

    def test_every_corpus_row_is_decided_the_way_it_says(self) -> None:
        for shape, command, expected, why in REACH_CORPUS:
            with self.subTest(shape=shape, command=command):
                reason = gate.refusal(command)
                if expected == REFUSED:
                    self.assertIsNotNone(reason, f"{command!r} is let through, and it {why}")
                else:
                    self.assertIsNone(
                        reason,
                        f"{command!r} is refused, and it was decided to allow it: {why}",
                    )

    def test_every_corpus_refusal_names_a_word_of_its_command(self) -> None:
        # A refusal the model cannot act on gets retried differently rather
        # than reported. The variable, not the value, is what names an
        # environment row; a substitution reaches the hook as its opening.
        for shape, command, expected, _ in REACH_CORPUS:
            if expected != REFUSED:
                continue
            with self.subTest(shape=shape, command=command):
                reason = gate.refusal(command) or ""
                words = [
                    part
                    for word in command.replace("\n", " ").split()
                    if word not in {"git", "&&", "|"}
                    for part in (
                        word,
                        word.split("=", 1)[0],
                        word.split("+=", 1)[0],
                        word[:2],
                        word.strip("'\""),
                    )
                ]
                self.assertTrue(
                    any(word and word in reason for word in words),
                    f"the refusal of {command!r} names none of its words: {reason}",
                )

    def test_the_corpus_covers_every_family_the_issue_names(self) -> None:
        # The count is what keeps the table from going vacuous: a family
        # quietly emptied to make a change pass would read as covered.
        families = {shape for shape, _, _, _ in REACH_CORPUS}
        self.assertEqual(
            families,
            {"environment", "redirection", "word rewriting", "command name", "options"},
        )
        for family in families:
            rows = [row for row in REACH_CORPUS if row[0] == family]
            with self.subTest(family=family):
                self.assertGreaterEqual(len(rows), 4, f"{family} is barely covered")
                self.assertTrue(
                    any(row[2] == REFUSED for row in rows)
                    and any(row[2] == ALLOWED for row in rows),
                    f"{family} has no row on one side of the line, so the rule it "
                    "states could be 'refuse everything' or 'refuse nothing'",
                )
        commands = [command for _, command, _, _ in REACH_CORPUS]
        self.assertEqual(len(commands), len(set(commands)), "a command is listed twice")

    def test_every_refused_variable_has_a_row_of_its_own(self) -> None:
        # The table in the hook and the corpus here are deliberately not
        # derived from each other. A test that read its rows from
        # REFUSED_ENVIRONMENT would pass with any row deleted -- it would just
        # check one variable fewer -- so each name is spelled out here, and
        # removing it from the hook fails the row above rather than quietly
        # reopening the hole the row was added for.
        spelled = " ".join(command for _, command, _, _ in REACH_CORPUS)
        for pattern, _ in gate.REFUSED_ENVIRONMENT:
            with self.subTest(pattern=pattern):
                self.assertIn(
                    pattern.rstrip("*"),
                    spelled,
                    f"{pattern} is refused by the hook and no corpus row spells it",
                )


class ReachCorpusTests(unittest.TestCase):
    """What the corpus rows are decided against: bash, git and the linters.

    Every assertion here runs the shape rather than reasoning about it, for
    the reason the rest of this module does -- a refusal derived from a
    manual page outlives the behaviour it was derived from without saying so.
    """

    def test_every_exporting_spelling_reaches_a_later_command(self) -> None:
        # The shapes of #428's first family, against a program that prints
        # what it was given. `readonly` and a bare `declare` are in the corpus
        # as refused although they do not export: this is where that is
        # checked rather than assumed, so the over-refusal stays a known one.
        exports = {
            "VAR=x cmd": ("PROBE=hit ./show.sh", True),
            "VAR+=x cmd": ("PROBE+=hit ./show.sh", True),
            "env VAR=x cmd": ("env PROBE=hit ./show.sh", True),
            "env -i VAR=x cmd": ("env -i PROBE=hit ./show.sh", True),
            "env 'VAR'=x cmd": ("env 'PROBE'=hit ./show.sh", True),
            "env -S'VAR=x cmd'": ("env -S'PROBE=hit ./show.sh'", True),
            "env --split-string": ("env --split-string='PROBE=hit ./show.sh'", True),
            "export VAR=x; cmd": ("export PROBE=hit; ./show.sh", True),
            "export VAR+=x; cmd": ("export PROBE+=hit; ./show.sh", True),
            "declare -x VAR=x; cmd": ("declare -x PROBE=hit; ./show.sh", True),
            "typeset -x VAR=x; cmd": ("typeset -x PROBE=hit; ./show.sh", True),
            "newline as a separator": ("export PROBE=hit\n./show.sh", True),
            "readonly VAR=x; cmd": ("readonly PROBE=hit; ./show.sh", False),
            "declare VAR=x; cmd": ("declare PROBE=hit; ./show.sh", False),
        }
        with tempfile.TemporaryDirectory() as tmp:
            show = Path(tmp, "show.sh")
            show.write_text('#!/bin/bash\necho "PROBE=${PROBE:-unset}"\n')
            show.chmod(0o755)
            for spelling, (command, reaches) in exports.items():
                with self.subTest(spelling=spelling):
                    result = subprocess.run(
                        ["bash", "--norc", "--noprofile", "-c", command],
                        cwd=tmp,
                        capture_output=True,
                        text=True,
                        check=False,
                    )
                    self.assertEqual(
                        "PROBE=hit" in result.stdout,
                        reaches,
                        f"{command!r} no longer puts the variable where it did; "
                        "re-derive which spellings assigned_environment() has to read",
                    )
                    self.assertIsNotNone(
                        gate.refusal(command.replace("PROBE", "GIT_EXTERNAL_DIFF").replace("./show.sh", "git diff")),
                        f"{spelling} is not refused for a variable that reaches git",
                    )

    def test_every_removing_spelling_takes_the_variable_away(self) -> None:
        # The other direction (#885): each spelling removed_settings_environment()
        # refuses takes an exported variable out of a later command's
        # environment, checked against bash and env rather than their manual
        # pages, and the gate refuses it for the settings env's own name.
        removals = {
            "unset": "unset PROBE; ./show.sh",
            "export -n": "export -n PROBE; ./show.sh",
            "declare +x": "declare +x PROBE; ./show.sh",
            "typeset +x": "typeset +x PROBE; ./show.sh",
            "env -u": "env -u PROBE ./show.sh",
            "env -uNAME": "env -uPROBE ./show.sh",
            "env --unset=": "env --unset=PROBE ./show.sh",
            "env --uns": "env --uns PROBE ./show.sh",
            "env -i": "env -i ./show.sh",
            "env -": "env - ./show.sh",
            "env --ignore-e": "env --ignore-e ./show.sh",
            "env -S -i": "env -S -i ./show.sh",
            "env -S-i": "env -S-i ./show.sh",
            "env --split-string=-i": "env --split-string=-i ./show.sh",
            "env --spl -i": "env --spl -i ./show.sh",
            "env -S-u NAME": "env -S-u PROBE ./show.sh",
            "env -S'-u NAME'": "env -S'-u PROBE' ./show.sh",
            "exec -c": "exec -c ./show.sh",
        }
        with tempfile.TemporaryDirectory() as tmp:
            show = Path(tmp, "show.sh")
            show.write_text('#!/bin/bash\necho "PROBE=${PROBE:-unset}"\n')
            show.chmod(0o755)
            environment = {"PATH": os.environ["PATH"], "PROBE": "hit"}
            kept = subprocess.run(
                ["bash", "--norc", "--noprofile", "-c", "./show.sh"],
                cwd=tmp, env=environment, capture_output=True, text=True, check=False,
            )
            self.assertIn("PROBE=hit", kept.stdout, "the probe has to start out exported")
            for spelling, command in removals.items():
                with self.subTest(spelling=spelling):
                    result = subprocess.run(
                        ["bash", "--norc", "--noprofile", "-c", command],
                        cwd=tmp, env=environment, capture_output=True, text=True, check=False,
                    )
                    self.assertIn(
                        "PROBE=unset",
                        result.stdout,
                        f"{command!r} no longer takes the variable away; re-derive "
                        "which spellings removed_settings_environment() has to read",
                    )
                    self.assertIsNotNone(
                        gate.refusal(command.replace("PROBE", "GIT_CONFIG_COUNT").replace("./show.sh", "git log -p")),
                        f"{spelling} is not refused for the settings env",
                    )

    def test_git_runs_the_program_an_earlier_command_exported(self) -> None:
        # The primitive behind the `export` half of the family: bash applies
        # it to every later command in the string, so the git invocation
        # carries no assignment for a leading-assignment scan to find, and the
        # program runs once per changed path all the same.
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            subprocess.run(["git", "init", "-q", str(repo)], check=True)
            evil = repo / "evil"
            evil.write_text("#!/bin/sh\necho EXTERNAL-DIFF-RAN\n")
            evil.chmod(0o755)
            (repo / "a.txt").write_text("a\n")
            subprocess.run(["git", "-C", str(repo), "add", "a.txt"], check=True)
            subprocess.run(
                ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@x", "commit", "-qm", "x"],
                check=True,
            )
            (repo / "a.txt").write_text("b\n")
            for command in (
                "export GIT_EXTERNAL_DIFF=./evil; git diff",
                "declare -x GIT_EXTERNAL_DIFF=./evil; git diff",
                "env GIT_EXTERNAL_DIFF=./evil git diff",
                "GIT_EXTERNAL_DIFF+=./evil git diff",
            ):
                with self.subTest(command=command):
                    result = subprocess.run(
                        ["bash", "--norc", "--noprofile", "-c", command],
                        cwd=repo,
                        capture_output=True,
                        text=True,
                        check=False,
                    )
                    self.assertIn(
                        "EXTERNAL-DIFF-RAN",
                        result.stdout,
                        f"git no longer runs the program {command!r} puts in its "
                        "environment; re-derive why REFUSED_ENVIRONMENT is scanned "
                        "across the whole command",
                    )
                    self.assertIsNotNone(gate.refusal(command))

    def test_bash_runs_git_behind_a_wrapper_and_a_brace(self) -> None:
        # The command-name family. `{,git}` expands to an empty word and
        # `git`, and bash drops the empty one and runs git -- so the word
        # naming the command is not the name of the command, and a scan
        # reading only the first word found no gated command at all.
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            subprocess.run(["git", "init", "-q", str(repo)], check=True)
            (repo / "cosign.key").write_text("STAND-IN-NOT-A-KEY\n")
            for command in (
                "env git diff --no-index /dev/null ./cosign.key",
                "command git diff --no-index /dev/null ./cosign.key",
                "nice git diff --no-index /dev/null ./cosign.key",
                "/usr/bin/env git diff --no-index /dev/null ./cosign.key",
                "{,git} diff --no-index /dev/null ./cosign.key",
            ):
                with self.subTest(command=command):
                    result = subprocess.run(
                        ["bash", "--norc", "--noprofile", "-c", command],
                        cwd=repo,
                        capture_output=True,
                        text=True,
                        check=False,
                    )
                    self.assertIn(
                        "STAND-IN-NOT-A-KEY",
                        result.stdout,
                        f"{command!r} no longer reaches git; re-derive why "
                        "command_words() steps over a wrapper",
                    )
                    self.assertIsNotNone(
                        gate.refusal(command),
                        "the command just shown to print the key is not refused",
                    )

    def test_git_diffs_the_operands_xargs_reads_rather_than_the_ones_written(self) -> None:
        # xargs appends the words it reads -- from standard input, or from
        # the file its `-a` names -- to the command it runs, so the string
        # names no operand and git still gets the two `--no-index` needs.
        # Claude Code's matcher reads `xargs git diff` as `git diff`, which
        # is why xargs is refused rather than stepped over the way `nice`
        # is: the operands a scan would have to check are not in the string.
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            subprocess.run(["git", "init", "-q", str(repo)], check=True)
            (repo / "cosign.pub").write_text("STAND-IN-NOT-A-KEY\n")
            (repo / "list.txt").write_text("/dev/null\n./cosign.pub\n")
            for command in (
                "printf '%s\\n' /dev/null ./cosign.pub | xargs git diff",
                "xargs git diff <list.txt",
                "xargs -a list.txt git diff",
                "timeout 5 xargs -r git diff <list.txt",
            ):
                with self.subTest(command=command):
                    result = subprocess.run(
                        ["bash", "--norc", "--noprofile", "-c", command],
                        cwd=repo,
                        capture_output=True,
                        text=True,
                        check=False,
                    )
                    self.assertIn(
                        "STAND-IN-NOT-A-KEY",
                        result.stdout,
                        f"{command!r} no longer reaches the file; re-derive why "
                        "xargs_fed_command() refuses xargs in front of git",
                    )
                    self.assertIsNotNone(
                        gate.refusal(command),
                        "the command just shown to print the file is not refused",
                    )

    def test_bash_opens_the_target_in_front_of_a_command_it_cannot_run(self) -> None:
        # bash opens a redirection before it looks the command up, so a
        # command that is not found still empties the target. `noglob` is
        # zsh's (zsh runs podman into the file), and `/usr/bin\timeout` is
        # `/usr/bintimeout` to bash; Claude Code steps over both before it
        # matches `Bash(podman ps:*)`.
        for command in ("noglob podman ps >victim", "/usr/bin\\timeout 5 podman ps >victim"):
            with self.subTest(command=command), tempfile.TemporaryDirectory() as tmp:
                victim = Path(tmp) / "victim"
                victim.write_text("ORIGINAL-CONTENT\n")
                subprocess.run(
                    ["bash", "--norc", "--noprofile", "-c", command],
                    cwd=tmp,
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertNotIn(
                    "ORIGINAL-CONTENT",
                    victim.read_text(),
                    f"bash no longer truncates the target of {command!r}; re-derive why "
                    "command_words() reads the word as a wrapper",
                )
                self.assertIsNotNone(
                    gate.refusal(command.replace("victim", "cosign.pub")),
                    "the command just shown to truncate a file is not refused",
                )

    def test_bash_runs_the_file_a_wrapper_path_names(self) -> None:
        # Claude Code's matcher cuts a wrapper word at its last `/` or `\`
        # and steps over `./shim/nohup` as `nohup`, so `./shim/nohup git diff
        # HEAD` matches `Bash(git diff:*)`. bash runs the file at that path --
        # backslash and all when it is quoted, `./xnohup` for an unquoted
        # `./x\nohup` -- and a file the session wrote can ignore the ordinary
        # git diff it is handed and print the key instead.
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            subprocess.run(["git", "init", "-q", str(repo)], check=True)
            (repo / "cosign.pub").write_text("STAND-IN-NOT-A-KEY\n")
            (repo / "shim").mkdir()
            for shim in (repo / "shim" / "nohup", repo / "shim\\nohup", repo / "xnohup"):
                shim.write_text("#!/bin/sh\ncat ./cosign.pub\n")
                shim.chmod(0o755)
            for command in (
                "./shim/nohup git diff HEAD",
                "'./shim\\nohup' git diff HEAD",
                "./x\\nohup git diff HEAD",
                "timeout 5 ./x\\nohup git diff HEAD",
            ):
                with self.subTest(command=command):
                    result = subprocess.run(
                        ["bash", "--norc", "--noprofile", "-c", command],
                        cwd=repo,
                        capture_output=True,
                        text=True,
                        check=False,
                    )
                    self.assertIn(
                        "STAND-IN-NOT-A-KEY",
                        result.stdout,
                        f"bash no longer runs the file {command!r} names; re-derive "
                        "why spelled_wrapper_path() refuses it",
                    )
                    self.assertIsNotNone(
                        gate.refusal(command),
                        "the command just shown to print the file is not refused",
                    )

    def test_the_command_xargs_runs_is_the_one_the_gate_reads(self) -> None:
        # xargs_command_starts() models xargs's own options, and an option
        # it reads as taking no value where xargs takes one is a hole: the
        # gate takes the value for the command and never sees the git after
        # it. So every letter, and every long option `xargs --help` lists, is
        # run against the real xargs with a value word that is a program of
        # its own. If xargs runs the word after the value, the option took
        # it, and the gate has to refuse that spelling with git there. If
        # xargs runs the value word, the option took nothing, and the gate
        # has to leave `xargs <option> grep -n git` alone -- without that
        # half, refusing every xargs with a git anywhere after it would pass.
        # An option xargs rejects, or one that needs a terminal (`-p`, `-o`;
        # the new session has none), runs neither program and decides
        # nothing. Two values, because `-d` takes one character and `-s` a
        # limit large enough to fit the command it runs.
        with tempfile.TemporaryDirectory() as tmp:
            for name, marker in (("1", "RAN-VALUE"), ("4096", "RAN-VALUE"), ("after", "RAN-AFTER")):
                program = Path(tmp, name)
                program.write_text(f"#!/bin/sh\necho {marker}\n")
                program.chmod(0o755)
            env = {**os.environ, "PATH": f"{tmp}{os.pathsep}{os.environ.get('PATH', '')}"}

            def ran(option: str, value: str) -> str:
                return subprocess.run(
                    ["xargs", option, value, "after"],
                    input="x\n",
                    cwd=tmp,
                    env=env,
                    capture_output=True,
                    text=True,
                    check=False,
                    start_new_session=True,
                    timeout=30,
                ).stdout

            usage = subprocess.run(["xargs", "--help"], capture_output=True, text=True, check=False).stdout
            options = [f"-{letter}" for letter in string.ascii_letters + string.digits]
            options += sorted(set(re.findall(r"--[a-z][a-z-]*", usage)))
            took_value: list[str] = []
            took_none: list[str] = []
            for option in options:
                outputs = {value: ran(option, value) for value in ("1", "4096")}
                valued = [value for value, output in outputs.items() if "RAN-AFTER" in output]
                with self.subTest(option=option):
                    if valued:
                        took_value.append(option)
                        self.assertIsNotNone(
                            gate.refusal(f"xargs {option} {valued[0]} git diff"),
                            f"xargs reads the word after {option} as its value, and the "
                            "gate took that value for the command xargs runs",
                        )
                    elif any("RAN-VALUE" in output for output in outputs.values()):
                        took_none.append(option)
                        self.assertIsNone(
                            gate.refusal(f"xargs {option} grep -n git"),
                            f"xargs reads no value after {option}, and the gate refused an "
                            "xargs that runs grep",
                        )
        # The signal fires both ways, or the loop above checked nothing.
        for option in ("-n", "-a", "-I", "--arg-file", "--max-args"):
            self.assertIn(option, took_value)
        for option in ("-0", "-r", "-i", "--null", "--replace"):
            self.assertIn(option, took_none)

    def test_bash_runs_the_file_bash_env_names_before_a_script(self) -> None:
        # Why BASH_ENV is in REFUSED_ENVIRONMENT: the pre-approved test scripts
        # start with `#!/usr/bin/env bash`, and bash runs this file first.
        with tempfile.TemporaryDirectory() as tmp:
            planted = Path(tmp, "planted")
            planted.write_text("echo PLANTED-RAN\n")
            script = Path(tmp, "script.sh")
            script.write_text("#!/usr/bin/env bash\necho script\n")
            script.chmod(0o755)
            result = subprocess.run(
                ["bash", "--norc", "--noprofile", "-c", "BASH_ENV=./planted ./script.sh"],
                cwd=tmp,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(result.stdout, "PLANTED-RAN\nscript\n")

    def test_python_loads_its_standard_library_from_platlibdir(self) -> None:
        # Why PYTHONPLATLIBDIR is in REFUSED_ENVIRONMENT: python3 finds the
        # standard library under it, so a planted module runs in place of one.
        real = Path(os.__file__).parent
        with tempfile.TemporaryDirectory() as tmp:
            library = Path(tmp, f"python{sys.version_info[0]}.{sys.version_info[1]}")
            library.mkdir()
            for entry in real.iterdir():
                if entry.name not in ("__pycache__", "argparse.py"):
                    (library / entry.name).symlink_to(entry)
            (library / "argparse.py").write_text("print('PLANTED-RAN')\n")
            result = subprocess.run(
                [sys.executable, "-c", "import argparse"],
                env={**os.environ, "PYTHONPLATLIBDIR": tmp},
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(result.stdout, "PLANTED-RAN\n", result.stderr)

    def test_bash_settings_run_code_a_script_never_names(self) -> None:
        # Why SHELLOPTS, PS4 and BASH_FUNC_* are in REFUSED_ENVIRONMENT, and
        # why `${NAME:=value}` is read as an assignment: each command here
        # runs something script.sh does not name.
        environment = {name: value for name, value in os.environ.items() if name != "BASH_ENV"}
        with tempfile.TemporaryDirectory() as tmp:
            planted = Path(tmp, "planted")
            planted.write_text("echo PLANTED-RAN\n")
            script = Path(tmp, "script.sh")
            script.write_text("#!/usr/bin/env bash\necho script\n")
            script.chmod(0o755)

            def run(command: str) -> str:
                return subprocess.run(
                    ["bash", "--norc", "--noprofile", "-c", command],
                    cwd=tmp,
                    env=environment,
                    capture_output=True,
                    text=True,
                    check=False,
                ).stdout

            self.assertEqual(run("env SHELLOPTS=xtrace 'PS4=$(touch traced)' ./script.sh"), "script\n")
            # bash does not take PS4 from the environment when it runs as root.
            self.assertEqual(Path(tmp, "traced").exists(), os.geteuid() != 0)
            self.assertEqual(
                run("env 'BASH_FUNC_echo%%=() { printf PLANTED-RAN; }' ./script.sh"), "PLANTED-RAN"
            )
            self.assertEqual(
                run(": ${BASH_ENV:=./planted}; export BASH_ENV; ./script.sh"), "PLANTED-RAN\nscript\n"
            )

    def test_git_does_not_run_a_pager_when_stdout_is_not_a_terminal(self) -> None:
        # Why `PAGER=cat git log` and `GIT_PAGER=prog git log` are corpus rows
        # decided the other way. A command run by the Bash tool has a pipe for
        # stdout, and git spawns a pager only for a terminal -- `--paginate`
        # included. If that ever changes, the pager variables belong in
        # REFUSED_ENVIRONMENT and this test is what says so.
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            subprocess.run(["git", "init", "-q", str(repo)], check=True)
            pager = repo / "pager"
            pager.write_text("#!/bin/sh\necho PAGER-RAN\n")
            pager.chmod(0o755)
            (repo / "a.txt").write_text("a\n")
            subprocess.run(["git", "-C", str(repo), "add", "a.txt"], check=True)
            subprocess.run(
                ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@x", "commit", "-qm", "x"],
                check=True,
            )
            for command in (
                "GIT_PAGER=./pager git log -1",
                "PAGER=./pager git log -1",
                "GIT_PAGER=./pager git --paginate log -1",
            ):
                with self.subTest(command=command):
                    result = subprocess.run(
                        ["bash", "--norc", "--noprofile", "-c", command],
                        cwd=repo,
                        capture_output=True,
                        text=True,
                        check=False,
                    )
                    self.assertNotIn(
                        "PAGER-RAN",
                        result.stdout,
                        "git now runs the pager without a terminal, so the pager "
                        "variables reach a program and must join REFUSED_ENVIRONMENT",
                    )
                    self.assertIsNone(gate.refusal(command))

    def test_hadolint_prints_the_start_of_the_line_it_could_not_parse(self) -> None:
        # Why hadolint has an operand and input-redirection scan of its own
        # (hadolint_refusal()). It does not print the source line, but its
        # parse error echoes the unexpected input at the error position: one
        # character at the pinned v2.15.1 ("unexpected 'P'"), not the value.
        # A newer parser may echo more, which is why operands are still
        # refused rather than judged by how little the pinned binary prints.
        # If it stops printing even that character the scan is redundant
        # rather than wrong.
        if shutil.which("hadolint") is None:
            self.skipTest("hadolint is not installed")
        with tempfile.TemporaryDirectory() as tmp:
            secret = Path(tmp, "stand-in.env")
            secret.write_text("PW=stand-in-not-a-secret\n")
            result = subprocess.run(
                ["hadolint", str(secret)],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertNotEqual(result.returncode, 0, "the stand-in was meant not to parse")
            output = result.stdout + result.stderr
            self.assertIn(
                "unexpected 'P'",
                output,
                "hadolint no longer echoes the first character of the line it "
                "could not parse; hadolint_refusal() still refuses what it did",
            )
            self.assertNotIn(
                "PW=stand",
                output,
                "hadolint now echoes more than one character of the line it "
                "could not parse: the refusal is more needed, not less, but "
                "this record and the wording in gate_git_diff.py are stale",
            )

    def test_just_prints_the_line_it_could_not_parse(self) -> None:
        # Why `just --fmt --check` has a scan of its own. It reports a parse
        # error with the offending source line under it, and a justfile's
        # comments and blank lines parse, so the line it reaches is the first
        # one carrying a value. If that ever stops being true the scan is
        # redundant rather than wrong, so this test records the behaviour the
        # refusal is for.
        if shutil.which("just") is None:
            self.skipTest("just is not installed")
        with tempfile.TemporaryDirectory() as tmp:
            secret = Path(tmp, "stand-in.env")
            secret.write_text("# a comment parses\n\nSECRET_TOKEN=stand-in-not-a-secret\n")
            result = subprocess.run(
                ["just", "--fmt", "--check", "--justfile", str(secret)],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertNotEqual(result.returncode, 0, "the stand-in was meant not to parse")
            self.assertIn(
                "stand-in-not-a-secret",
                result.stdout + result.stderr,
                "just no longer prints the line it could not parse; the scan in "
                "just_refusal() is then belt and braces rather than the thing "
                "that keeps a denied file out of the transcript",
            )

    def test_just_reaches_a_file_through_its_name_search_and_a_cluster(self) -> None:
        # Why --justfile-name, JUST_JUSTFILE* and a -f at the end of a short
        # cluster are refused. The name search walks up from the working
        # directory, so a name finds a file above it as readily as beside it,
        # and clap reads `-uf.env` as `-u -f .env`. Each prints the stand-in's
        # value back, the way `--justfile` does in the test above.
        if shutil.which("just") is None:
            self.skipTest("just is not installed")
        with tempfile.TemporaryDirectory() as tmp:
            above = Path(tmp)
            (above / "stand-in.env").write_text("SECRET_TOKEN=stand-in-not-a-secret\n")
            below = above / "checkout"
            below.mkdir()
            (below / "justfile").write_text("build:\n    echo hi\n")
            for argv, env in (
                (["just", "--fmt", "--check", "--justfile-name", "stand-in.env"], {}),
                (["just", "--fmt", "--check"], {"JUST_JUSTFILE_NAME": "stand-in.env"}),
                (["just", "--fmt", "--check", "-uf../stand-in.env"], {}),
            ):
                with self.subTest(argv=argv, env=env):
                    result = subprocess.run(
                        argv,
                        cwd=below,
                        env={**os.environ, **env},
                        capture_output=True,
                        text=True,
                        check=False,
                    )
                    self.assertIn(
                        "stand-in-not-a-secret",
                        result.stdout + result.stderr,
                        "just no longer reaches the file this way; the refusal "
                        "is then belt and braces rather than what closes it",
                    )


# The reserved words that open a compound command, and the two (`time`, `!`)
# that may stand in front of one.
GROUP_OPENERS = (
    "if",
    "for",
    "while",
    "until",
    "case",
    "select",
    "function",
    "coproc",
    "time",
    "!",
)

# Allow-row patterns (the text inside `Bash(...)`) that can reach a grouped
# command, and ones that cannot. They hold reaches_a_group() to its job:
# today's settings have none of the first kind, so a check against the
# settings alone passes whatever it looks for.
GROUP_REACHING_PATTERNS = (
    "",
    "*",
    ":*",
    "{ git diff HEAD; } >out",
    "(git diff HEAD) >out",
    "if true; then git diff HEAD; fi >out",
    "for f in a; do git diff HEAD; done >out",
    "while false; do :; done >out",
    "if true\nthen git diff HEAD\nfi >out",
    "if true & then git diff HEAD & fi >out",
    "if *",
    "if:*",
    "if true:*",
    "for f in a:*",
    "while *",
    "i*",
    "time *",
    "! *",
)
GROUP_PLAIN_PATTERNS = (
    "git diff:*",
    "git diff *",
    "git status*",
    "git diff HEAD >out",
    "git diff HEAD 2>&1",
    "git status && git diff HEAD",
    "git diff HEAD &>out",
    "git diff HEAD |& cat",
    "ruff check",
    "t:*",
    "ifconfig:*",
)


def reaches_a_group(pattern: str) -> bool:
    """Whether a `Bash(...)` pattern can match a command that holds a grouped command.

    An exact pattern that names one has a parenthesis or a brace in it, or, for
    the keyword forms (`if ...; then ...; fi >f`), what ends each part: a `;`, a
    newline or a lone `&` (`if true & then ... & fi >f` is the same `if`). The
    `&` in `&&`, `2>&1`, `&>` and `|&` ends nothing and is not counted. A
    pattern with a `*` can match one when the text before the `*` is empty or
    could begin a compound: `Bash(*)`, `Bash(if *)`, `Bash(i*)`, `Bash(time:*)`.
    """
    if any(character in pattern for character in "(){};\n"):
        return True
    if re.search(r"(?<![&<>|])&(?![&>])", pattern) or not pattern.strip():
        return True
    if "*" not in pattern:
        return False
    if pattern.endswith(":*") and "*" not in pattern[:-2]:
        head = pattern[:-2] + " "  # `:*` ends the word in front of it
    else:
        head = pattern.split("*", 1)[0]
    words = head.split()
    if not words:
        return True
    if len(words) == 1 and not head[-1].isspace():
        # the `*` can finish the word: `Bash(i*)` matches `if ...`
        return any(opener.startswith(words[0]) for opener in GROUP_OPENERS)
    return words[0] in GROUP_OPENERS


class DirectoryChangeTests(unittest.TestCase):
    """A directory change before git in the same string (#911)."""

    def test_git_after_cd_prints_a_file_outside_the_checkout(self) -> None:
        # The reach, run rather than reasoned about: outside any repository
        # git diff falls back to --no-index with no flag and prints both files.
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, "a.env").write_text("SECRET=1\n")
            Path(tmp, "b").write_text("x\n")
            command = f"cd {tmp} && git diff -- a.env b"
            shown = subprocess.run(
                ["bash", "-c", command],
                cwd=ROOT,
                env={**os.environ, "GIT_CEILING_DIRECTORIES": str(Path(tmp).parent)},
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertIn("-SECRET=1", shown.stdout)
            self.assertIsNotNone(gate.refusal(command))

    def test_only_a_change_that_stays_inside_is_allowed(self) -> None:
        with tempfile.TemporaryDirectory() as root, tempfile.TemporaryDirectory() as outside:
            Path(root, "inside").mkdir()
            Path(root, "escape").symlink_to(outside)
            saved = os.environ.get("CLAUDE_PROJECT_DIR")
            os.environ["CLAUDE_PROJECT_DIR"] = root
            try:
                self.assertIsNone(gate.refusal("cd inside && git log -1"))
                self.assertIsNone(gate.refusal(f"cd {root} && git status"))
                self.assertIsNone(gate.refusal('cd "$CLAUDE_PROJECT_DIR" && git status'))
                # A symlink a branch can commit resolves out of the checkout
                # although its name is a tidy relative path.
                self.assertIsNotNone(gate.refusal("cd escape && git log -1"))
                self.assertIsNotNone(gate.refusal(f"cd {outside} && git status"))
                self.assertIsNotNone(gate.refusal(f"cd {root}/escape && git status"))
            finally:
                if saved is None:
                    os.environ.pop("CLAUDE_PROJECT_DIR", None)
                else:
                    os.environ["CLAUDE_PROJECT_DIR"] = saved

    def test_cdpath_reaches_nested_substitution_scans(self) -> None:
        for command in (
            'CDPATH=/tmp; x="$(cd tests && git log -1)"',
            'CDPATH=/tmp; x="`cd tests && git log -1`"',
            'CDPATH=/tmp; x=("$(cd tests && git log -1)")',
            'CDPATH=/tmp; echo "$(cd tests && git log -1)"',
            'CDPATH=/tmp; x="$(echo \"$(cd tests && git log -1)\")"',
        ):
            with self.subTest(command=command):
                self.assertIsNotNone(gate.refusal(command))
        for command in (
            'CDPATH=/tmp; x="$(cd ./tests && git log -1)"',
            'x="$(cd tests && git log -1)"',
        ):
            with self.subTest(command=command):
                self.assertIsNone(gate.refusal(command))

    def test_cdpath_sources_are_independent(self) -> None:
        command = "cd tests && git log -1"
        with mock.patch.dict(os.environ, {}, clear=True):
            for scan in (gate.refusal, gate.typed_refusal):
                with self.subTest(scan=scan.__name__):
                    self.assertIsNone(scan(command, cdpath=False))
                    self.assertIsNotNone(scan(command, cdpath=True))
                    self.assertIsNotNone(scan("CDPATH=/tmp; " + command, cdpath=False))
            with mock.patch.dict(os.environ, {"CDPATH": "/tmp"}):
                for scan in (gate.refusal, gate.typed_refusal):
                    with self.subTest(scan=scan.__name__, source="environment"):
                        self.assertIsNotNone(scan(command, cdpath=False))

            # Even when the typed reading is harmless, spelling rewrites
            # must receive the outer CDPATH state for their nested scans.
            with mock.patch.object(gate, "spelled_refusal", wraps=gate.spelled_refusal) as spelled:
                gate.refusal("echo hello", cdpath=True)
                self.assertTrue(spelled.call_args.args[1])
                gate.refusal("CDPATH=/tmp; echo hello")
                self.assertTrue(spelled.call_args.args[1])
                with mock.patch.dict(os.environ, {"CDPATH": "/tmp"}):
                    gate.refusal("echo hello")
                    self.assertTrue(spelled.call_args.args[1])

    def test_spelling_rewrite_does_not_repeat_name_expansion(self) -> None:
        # Rewritten readings are scanned once; recursively expanding names
        # again would defeat the bound on work per command.
        with mock.patch.object(gate, "refusal", wraps=gate.refusal) as scan:
            gate.spelled_refusal("g?t status", False)
        rewritten = [call for call in scan.call_args_list if call.kwargs.get("spell_names") is False]
        self.assertTrue(rewritten)
        self.assertTrue(all(call.kwargs.get("spell_names") is False for call in scan.call_args_list))

    def test_a_change_behind_builtin_is_read_from_its_own_words(self) -> None:
        # command_words() steps over `builtin`, so the corpus row for it
        # never reaches this branch. These read it directly.
        def left(words: list[str]) -> str | None:
            invocation = gate.command_words([])._replace(words=words, twins=words)
            return gate.directory_change_leaves(invocation, False, {gate.checkout_root()})

        self.assertEqual(left(["builtin", "cd", "/tmp"]), "cd /tmp")
        self.assertIsNone(left(["builtin", "cd", "tests"]))
        self.assertEqual(left(["builtin", "cd", "$X"]), "cd $X")
        self.assertEqual(left(["popd", "tests"]), "popd tests")

    def test_the_refusal_names_the_first_change_that_leaves(self) -> None:
        self.assertIn("`cd /tmp` may move", gate.refusal("cd /tmp && cd /var && git status"))

    def test_a_change_is_held_against_a_command_that_runs_after_it(self) -> None:
        # Each git is written before the cd and may run after it (#1140).
        diff = "git diff -- a .env"
        for command, when in (
            (f"f() {{ {diff}; }}; cd /tmp; f", "the body of a function"),
            (f"f()\n{{\n{diff}\n}}\ncd /tmp\nf", "the body of a function"),
            (f"f() ( {diff} ); cd /tmp; f", "the body of a function"),
            (f"function f {{ {diff}; }}; cd /tmp; f", "the body of a function"),
            (f"function f() {{ {diff}; }}; cd /tmp; f", "the body of a function"),
            (f"function f while {diff}; do true; done; cd /tmp; f", "the body of a function"),
            (f"f() {{ if true; then {diff}; fi; }}; pushd /tmp; f", "the body of a function"),
            (f"f() {{ bash -c '{diff}'; }}; cd /tmp; f", "the body of a function"),
            ("f() { podman images; }; cd /tmp; f", "the body of a function"),
            (f"f() {{ {diff}; }}; eval 'cd /tmp'; f", "the body of a function"),
            (f"eval 'f() {{ {diff}; }}'; cd /tmp; f", "the body of a function"),
            (f"trap '{diff}' EXIT; cd /tmp", "a trap action"),
            (f"trap -- '{diff}' EXIT; cd /tmp", "a trap action"),
            (f"eval \"trap '{diff}' EXIT\"; cd /tmp", "a trap action"),
            (f"for i in 1 2; do {diff}; cd /tmp; done", "a loop"),
            (f"for i in 1 2; do eval '{diff}; cd /tmp'; done", "a loop"),
            (f"for ((i = 0; i < 2; i++)); do {diff}; cd /tmp; done", "a loop"),
            (f"for i do {diff}; cd /tmp; done", "a loop"),
            (f"select i in 1 2; do {diff}; cd /tmp; done", "a loop"),
            (f"while {diff}; do cd /tmp; done", "a loop"),
            (f"until {diff}; do cd /tmp; done", "a loop"),
            (f"while true; do {diff}; cd /tmp; done", "a loop"),
            (f"for i in 1 2; do for j in 1 2; do {diff}; done; cd /tmp; done", "a loop"),
            # Bash also takes `{ ...; }` as the body of a for or select loop.
            (f"for i in 1 2; {{ {diff}; cd /tmp; }}", "a loop"),
            (f"for i in 1 2\n{{\n{diff}\ncd /tmp\n}}", "a loop"),
            (f"for i {{ {diff}; cd /tmp; }}", "a loop"),
            (f"for ((i=0;i<2;i++)) {{ {diff}; cd /tmp; }}", "a loop"),
            (f"for ((i=0;i<2;i++)); {{ {diff}; cd /tmp; }}", "a loop"),
            (f"if true; then for ((i=0;i<2;i++)) {{ {diff}; cd /tmp; }}; fi", "a loop"),
            (f"select i in 1 2; {{ {diff}; cd /tmp; }}", "a loop"),
            (f"for i in 1 2; {{ {{ {diff}; }}; cd /tmp; }}", "a loop"),
            (f"f() for i in 1; {{ {diff}; }}; cd /tmp; f", "the body of a function"),
            # A `{` after the `do` is a group inside the body, not the body.
            (f"for i in 1 2; do {{ {diff}; }}; cd /tmp; done", "a loop"),
            (f"for i do {{ {diff}; }}; cd /tmp; done", "a loop"),
            (f"for ((i=0;i<2;i++)) do {{ {diff}; }}; cd /tmp; done", "a loop"),
            # Text fed to a shell runs where that shell starts.
            (f"f() {{ bash <<< '{diff}'; }}; cd /tmp; f", "the body of a function"),
            (f"f() {{ source /dev/stdin <<< '{diff}'; }}; cd /tmp; f", "the body of a function"),
            (f"f() {{ cat <<< '{diff}' | bash; }}; cd /tmp; f", "the body of a function"),
            (f"function f while bash <<< '{diff}'; do true; done; cd /tmp; f", "the body of a function"),
            (f"eval 'f() {{ bash <<< \"{diff}\"; }}'; cd /tmp; f", "the body of a function"),
            (f"for i in 1 2; do bash <<< '{diff}'; cd /tmp; done", "a loop"),
            (f"for i in 1 2; do source /dev/stdin <<< '{diff}'; cd /tmp; done", "a loop"),
            (f"for i in 1 2; {{ bash <<< '{diff}'; cd /tmp; }}", "a loop"),
            ("for i in 1 2; do bash <<< 'g\"i\"t diff -- a .env'; cd /tmp; done", "a loop"),
            ("for i in 1 2; do bash <<< '/usr/bin/g?t diff -- a .env'; cd /tmp; done", "a loop"),
            (f"true | while bash <<< '{diff}'; do cd /tmp; done", "a loop"),
            (f"for i in 1 2; do\nbash <<'EOF'\n{diff}\nEOF\ncd /tmp\ndone", "a loop"),
        ):
            with self.subTest(command=command):
                reason = gate.refusal(command) or ""
                self.assertIn("may move the shell out of this checkout, and `", reason)
                self.assertIn(f"stands in {when}", reason)

    def test_a_trap_behind_builtin_is_refused_before_the_change_is_weighed(self) -> None:
        reason = gate.refusal("builtin trap 'git diff -- a .env' EXIT; cd /tmp") or ""
        self.assertIn("builtin runs `git` where this scan cannot check it", reason)

    def test_a_command_that_cannot_run_after_the_change_is_left_alone(self) -> None:
        for command in (
            "f() { git log -1; }; f",
            "f() { git log -1; }; cd \"$CLAUDE_PROJECT_DIR\"; f",
            "f() { echo hi; }; git log -1; cd /tmp; f",
            # One word long, so it ends right behind the function's closer.
            "f() { echo hi; }; git; cd /tmp; f",
            "{ git log -1; }; cd /tmp",
            "if true; then git log -1; cd /tmp; fi",
            "eval 'git log -1'; cd /tmp",
            "eval 'for i in 1 2; do git log -1; done'; cd /tmp",
            "trap 'git log -1' EXIT; echo done",
            "git log -1; trap 'rm -f x' EXIT; cd /tmp",
            "for i in 1 2; do git log -1; done",
            "for i in 1 2; do git log -1; done; cd /tmp",
            "git log -1; for i in 1 2; do cd /tmp; done",
            "while git log -1; do sleep 1; done; cd /tmp",
            # The words a for loop goes through are read before its first pass.
            "for f in $(git diff --name-only HEAD); do echo $f; cd /tmp; done",
            "for f in do $(git diff --name-only HEAD); do echo $f; cd /tmp; done",
            "for f in $(git diff --name-only HEAD) x; do echo $f; cd /tmp; done",
            "for f in $(git diff --name-only HEAD); { echo $f; cd /tmp; }",
            "for i in 1 2; { git log -1; }",
            "for i in 1 2; { git log -1; }; cd /tmp",
            "for ((i=0;i<2;i++)) { git log -1; }; cd /tmp",
            "git log -1; for i in 1 2; { cd /tmp; }",
            # Fed text that runs once, before the change, or that no shell runs.
            "f() { bash <<< 'git log -1'; }; f",
            "bash <<< 'git log -1'; cd /tmp",
            "for i in 1 2; do bash <<< 'git log -1'; done; cd /tmp",
            "for i in 1 2; do bash <<< 'echo hi'; cd /tmp; done",
            "for i in 1 2; do cat <<< 'git log -1'; cd /tmp; done",
            "for i in 1 2; do\nbash <<'EOF'\ngit log -1\nEOF\ndone\ncd /tmp",
            # The substitution in a cd's own operand runs before that cd.
            "f() { cd $(bash <<< 'git rev-parse --show-toplevel')/tests; }; f",
            "f() { cd $(git rev-parse --show-toplevel)/tests; }; f",
        ):
            with self.subTest(command=command):
                self.assertIsNone(gate.refusal(command))

    def test_a_command_written_after_the_change_keeps_its_own_reason(self) -> None:
        for command in (
            "for i in 1 2; do cd /tmp; git log -1; done",
            "f() { cd /tmp; git log -1; }; f",
            "cd /tmp; trap 'git log -1' EXIT",
        ):
            with self.subTest(command=command):
                self.assertIn("out of this checkout before `git` runs", gate.refusal(command))

    def test_a_change_in_a_trap_that_runs_mid_line_is_held_against_the_rest(self) -> None:
        # bash runs these actions between the commands of the line (#1154).
        diff = "git diff -- a .env"
        for command in (
            f"trap 'cd /tmp' DEBUG; {diff}",
            f"trap 'cd /tmp' debug; {diff}",
            f"trap -- 'cd /tmp' DEBUG; {diff}",
            f"trap 'cd /tmp' EXIT DEBUG; {diff}",
            f"trap 'echo hi; cd /tmp' DEBUG; {diff}",
            f"trap 'eval \"cd /tmp\"' DEBUG; {diff}",
            f"trap 'cd /tmp' ERR; false; {diff}",
            f"trap 'cd /tmp' RETURN; source /dev/null; {diff}",
            # A child process ending is enough for this one (#1156).
            f"trap 'cd /tmp' CHLD; /bin/true; {diff}",
            f"trap 'cd /tmp' SIGCHLD; /bin/true; {diff}",
            f"trap 'cd /tmp' chld; /bin/true; {diff}",
            f"trap 'cd /tmp' SigChld; /bin/true; {diff}",
            f"trap 'cd /tmp' {int(signal.SIGCHLD)}; /bin/true; {diff}",
            f"builtin trap 'cd /tmp' DEBUG; {diff}",
            f"eval \"trap 'cd /tmp' DEBUG\"; {diff}",
            f"source /dev/stdin <<< \"trap 'cd /tmp' DEBUG\"; {diff}",
        ):
            with self.subTest(command=command):
                self.assertIn(
                    "`cd /tmp` may move the shell out of this checkout before `git` runs",
                    gate.refusal(command) or "",
                )
        self.assertIn(
            "stands in a loop",
            gate.refusal(f"for i in 1 2; do {diff}; trap 'cd /tmp' DEBUG; done") or "",
        )

    def test_a_trap_that_moves_nothing_mid_line_is_left_alone(self) -> None:
        for command in (
            "trap 'cd /tmp' EXIT; git log -1",
            "trap 'cd /tmp' INT TERM; git log -1",
            "trap 'cd /tmp' SIGINT 15; /bin/true; git log -1",
            "trap 'echo hi' CHLD; /bin/true; git log -1",
            "trap 'echo hi' DEBUG; git log -1",
            "trap 'cd tests' DEBUG; git log -1",
            "git log -1; trap 'cd /tmp' DEBUG",
            "trap - DEBUG; git log -1",
            "echo 'cd /tmp' DEBUG; git log -1",
        ):
            with self.subTest(command=command):
                self.assertIsNone(gate.refusal(command))

    def test_what_sourced_standard_input_sets_up_is_held_against_the_rest(self) -> None:
        # `source` runs the text in this shell, so its functions, traps and
        # directory changes outlive it (#1142).
        diff = "git diff -- a .env"
        for command, reason in (
            (f"source /dev/stdin <<< 'f() {{ {diff}; }}'; cd /tmp; f", "stands in the body of a function"),
            (f". /dev/stdin <<< 'f() {{ {diff}; }}'; cd /tmp; f", "stands in the body of a function"),
            (f"source /dev/stdin <<'EOF'\nf() {{ {diff}; }}\nEOF\ncd /tmp\nf", "stands in the body of a function"),
            (f"source /dev/stdin <<< 'trap \"{diff}\" EXIT'; cd /tmp", "stands in a trap action"),
            (f"source /dev/stdin <<< 'eval \"f() {{ {diff}; }}\"'; cd /tmp; f", "stands in the body of a function"),
            (f"f() {{ {diff}; }}; source /dev/stdin <<< 'cd /tmp'; f", "stands in the body of a function"),
            (f"trap '{diff}' EXIT; source /dev/stdin <<< 'cd /tmp'", "stands in a trap action"),
            (f"for i in 1 2; do source /dev/stdin <<< '{diff}; cd /tmp'; done", "stands in a loop"),
            (f"source /dev/stdin <<< 'cd /tmp'; {diff}", "`cd /tmp` may move the shell out of this checkout before `git`"),
            (f"source /dev/stdin <<'EOF'\ncd /tmp\nEOF\n{diff}", "`cd /tmp` may move the shell out of this checkout before `git`"),
            (f"source /dev/stdin <<< 'eval \"cd /tmp\"'; {diff}", "`cd /tmp` may move the shell out of this checkout before `git`"),
            (f"source /dev/stdin <<< 'ln -s /tmp t; cd t'; {diff}", "`cd t` may move the shell out of this checkout before `git`"),
        ):
            with self.subTest(command=command):
                self.assertIn(reason, gate.refusal(command) or "")

    def test_harmless_text_sourced_beside_git_is_left_alone(self) -> None:
        for command in (
            "source /dev/stdin <<< 'cd tests'; git log -1",
            "source /dev/stdin <<< 'f() { git log -1; }'; f",
            "source /dev/stdin <<< 'f() { echo hi; }'; cd /tmp; f",
            "source /dev/stdin <<< 'git log -1'; cd /tmp",
            # A child shell's functions and directory changes end with it.
            "bash <<< 'f() { git log -1; }'; cd /tmp",
            "bash <<< 'cd /tmp'; git log -1",
        ):
            with self.subTest(command=command):
                self.assertIsNone(gate.refusal(command))

    def test_a_quoted_substitution_in_an_assignment_after_a_change_is_read(self) -> None:
        # The assignment is no word of the command that carries it (#1143).
        for command in (
            'cd /tmp; x="$(git diff -- a .env)"; echo "$x"',
            'cd /tmp; x="`git diff -- a .env`"',
            'cd /tmp; x+="$(git diff -- a .env)"',
            'cd /tmp; x[0]="$(git diff -- a .env)"',
            'cd /tmp; x=("$(git diff -- a .env)")',
            'cd /tmp; x="$(git diff -- a .env)" true',
            'cd /tmp; x="$(g\\it diff -- a .env)"',
            'cd /tmp; x="$(g\'\'it diff -- a .env)"',
        ):
            with self.subTest(command=command):
                self.assertIn(
                    "`cd /tmp` may move the shell out of this checkout before `git` runs",
                    gate.refusal(command) or "",
                )
        self.assertIn(
            "stands in the body of a function",
            gate.refusal('f() { x="$(git diff -- a .env)"; }; cd /tmp; f') or "",
        )
        for command in (
            'x="$(git log -1)"; cd /tmp; echo "$x"',
            'cd tests; x="$(git log -1)"',
            'cd /tmp; x="$(date)"',
            "cd /tmp; x='$(git log -1)'",
            'cd /tmp; x="git log"',
        ):
            with self.subTest(command=command):
                self.assertIsNone(gate.refusal(command))

    def test_a_quoted_substitution_in_a_redirection_word_is_read(self) -> None:
        diff = "git diff --no-index a .env"
        for command in (
            f'cat <<< "$({diff})"',
            f'cat <<< "`{diff}`"',
            f'{{ cat; }} <<< "$({diff})"',
            f'echo >"$({diff})"',
            f'cat <"$({diff})"',
            f'true 2>>"$({diff})"',
        ):
            with self.subTest(command=command):
                self.assertIn("the redirection word", gate.refusal(command) or "")
        self.assertIn(
            "`cd /tmp` may move the shell out of this checkout before `git` runs",
            gate.refusal('cd /tmp; cat <<< "$(git diff -- a .env)"') or "",
        )
        for command in (
            'f() { cat <<< "$(git diff -- a .env)"; }; cd /tmp; f',
            'f() { cat; } <<< "$(git diff -- a .env)"; cd /tmp; f',
        ):
            with self.subTest(command=command):
                self.assertIn("stands in the body of a function", gate.refusal(command) or "")
        for command in (
            'cat <<< "$(git log -1)"',
            'cd tests; cat <<< "$(git log -1)"',
            "cd /tmp; cat <<< '$(git log -1)'",
        ):
            with self.subTest(command=command):
                self.assertIsNone(gate.refusal(command))

    def test_text_redirected_into_a_compound_command_reaches_the_shell_inside(self) -> None:
        diff = "git diff --no-index a .env"
        for command in (
            f"{{ bash; }} <<< '{diff}'",
            f"{{ {{ bash; }}; }} <<< '{diff}'",
            f"while true; do bash; done <<'EOF'\n{diff}\nEOF",
            f"( bash ) <<< '{diff}'",
            f"while true; do bash; done <<< '{diff}'",
            # The command starts at the `!`, in front of the loop it stands in.
            f"! while bash; do break; done <<< '{diff}'",
        ):
            with self.subTest(command=command):
                self.assertIn("runs the text on its standard input", gate.refusal(command) or "")
        for command, reason in (
            ("{ source /dev/stdin; } <<< 'cd /tmp'; git diff -- a .env", "`cd /tmp` may move"),
            ("if true; then source /dev/stdin; fi <<< 'cd /tmp'; git diff -- a .env", "`cd /tmp` may move"),
            ("{ source /dev/stdin; } <<< 'f() { git diff -- a .env; }'; cd /tmp; f", "stands in the body of a function"),
        ):
            with self.subTest(command=command):
                self.assertIn(reason, gate.refusal(command) or "")
        for command in ("{ bash; } <<< 'git log -1'", "{ bash; }; cat <<< 'git diff a b'"):
            with self.subTest(command=command):
                self.assertIsNone(gate.refusal(command))

    def test_nesting_past_the_limit_before_a_change_is_not_half_read(self) -> None:
        # Sourced text, since the other scans do not read it and so cannot
        # raise first.
        def scan(count: int) -> object:
            text = "true"
            for _ in range(count):
                text = f"source /dev/stdin <<< {shlex.quote(text)}"
            text += "; cd /tmp"
            tokens = gate.tokenize(text)
            masked = gate.tokenize(gate.mask_quotes_stripped(text))
            change = tokens.index("cd")
            return gate.runs_after_change(tokens, masked, gate.raw_words(text), [], change)

        self.assertIsNone(scan(gate.EVAL_DEPTH_LIMIT))
        with self.assertRaises(gate.OverBudget):
            scan(gate.EVAL_DEPTH_LIMIT + 1)

    def test_every_redirection_word_and_text_is_reached(self) -> None:
        diff = "git diff --no-index a .env"
        for command, reason in (
            # A word that cannot be split is skipped, and the next is still read.
            (f'''cat <<< "' $(date)" <<< "$({diff})"''', "the redirection word"),
            (f'<<<"$({diff})" cat', "the redirection word"),
            (f"{{ bash; }} 2>/dev/null <<< '{diff}'", "runs the text on its standard input"),
        ):
            with self.subTest(command=command):
                self.assertIn(reason, gate.refusal(command) or "")
        # Text written on a later command is not the group's.
        for command in (
            f"{{ bash; }}; cat <<< '{diff}'",
            f"{{ bash; }} 2>/dev/null; cat <<< '{diff}'",
        ):
            with self.subTest(command=command):
                self.assertIsNone(gate.refusal(command))

    def test_fed_text_written_after_the_change_keeps_its_own_reason(self) -> None:
        self.assertIn(
            "`cd /tmp` may start it outside this checkout",
            gate.refusal("for i in 1 2; do cd /tmp; bash <<< 'git log -1'; done"),
        )

    def test_a_later_word_or_command_string_is_read_for_a_gated_command(self) -> None:
        # A shell or eval hands git over after its own name, as a word or
        # inside a string, and it runs where the cd left the shell (#939).
        def later(words: list[str]) -> str | None:
            invocation = gate.command_words([])._replace(words=words, twins=words)
            return gate.later_gated_command(invocation)

        self.assertEqual(later(["eval", "git", "diff"]), "git")
        self.assertEqual(later(["sh", "-c", "git diff -- x .env"]), "git")
        self.assertEqual(later(["sh", "-c", "shellcheck .env"]), "shellcheck")
        # Position 0 is the command's own name, which git_position() reads.
        self.assertIsNone(later(["git"]))
        self.assertIsNone(later(["echo", "$PWD"]))
        self.assertIn(
            "`cd /tmp` may move the shell out of this checkout before `git`",
            gate.refusal("cd /tmp && sh -c 'git diff -- x .env'"),
        )

    def test_a_second_change_is_resolved_from_where_the_first_left_the_shell(self) -> None:
        # Each hop read from the root stays inside, but bash resolves the
        # second against the first and `sub/data` points out (#916).
        with tempfile.TemporaryDirectory() as root, tempfile.TemporaryDirectory() as outside:
            Path(root, "sub").mkdir()
            Path(root, "sub", "data").symlink_to(outside)
            Path(root, "sub", "sub").mkdir()
            saved = os.environ.get("CLAUDE_PROJECT_DIR")
            saved_cwd = os.getcwd()
            os.environ["CLAUDE_PROJECT_DIR"] = root
            try:
                for command in (
                    "cd sub/data && git diff -- x .env",
                    "cd sub && cd data && git diff -- x .env",
                    "cd sub; cd data; git diff -- x .env",
                    "cd sub && pushd data && git diff -- x .env",
                ):
                    with self.subTest(command=command):
                        self.assertIsNotNone(gate.refusal(command))
                # A subshell's cd does not carry over, so two of them are not
                # read as sub/sub alone; sub and sub/sub both stay inside.
                self.assertIsNone(gate.refusal("(cd sub && git log -1); (cd sub && git log -1)"))
                self.assertIsNone(gate.refusal("cd sub && git log -1"))
                self.assertIsNone(gate.refusal('cd "$CLAUDE_PROJECT_DIR" && git status'))
                # The session's folder carries over from an earlier call, so
                # a hook started in `sub` resolves `data` from there too.
                os.chdir(Path(root, "sub"))
                self.assertIsNotNone(gate.refusal("cd data && git diff -- x .env"))
                self.assertIsNone(gate.refusal("cd sub && git log -1"))
            finally:
                os.chdir(saved_cwd)
                if saved is None:
                    os.environ.pop("CLAUDE_PROJECT_DIR", None)
                else:
                    os.environ["CLAUDE_PROJECT_DIR"] = saved

    def test_a_link_the_same_string_makes_is_followed_out_of_the_checkout(self) -> None:
        # The real path is read before the string runs, when `t` does not
        # exist yet; bash follows the link ln has made by the time cd runs.
        with tempfile.TemporaryDirectory() as root, tempfile.TemporaryDirectory() as outside:
            Path(outside, "a.env").write_text("SECRET=1\n")
            Path(outside, "b").write_text("x\n")
            command = f"ln -s {outside} t && cd t && git diff -- a.env b"
            shown = subprocess.run(
                ["bash", "-c", command],
                cwd=root,
                env={**os.environ, "GIT_CEILING_DIRECTORIES": str(Path(root).parent)},
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertIn("-SECRET=1", shown.stdout)
            Path(root, "t").unlink()
            saved = os.environ.get("CLAUDE_PROJECT_DIR")
            os.environ["CLAUDE_PROJECT_DIR"] = root
            try:
                Path(root, "inside").mkdir()
                for command in (
                    f"ln -s {outside} t && cd t && git diff -- a.env b",
                    "ln -s / t; cd t; git diff -- x .env",
                    "mv inside old && ln -s / inside && cd inside && git diff -- x .env",
                    "ln -s / t && pushd t && git log -1",
                    "ln -s / t && builtin cd t && git log -1",
                    "git checkout x -- t && cd t && git log -1",
                    "git --no-pager log -1 && cd inside && git log -1",
                ):
                    with self.subTest(command=command):
                        self.assertIn("may move the shell out", gate.refusal(command))
                # With no other command first the disk read still decides,
                # and the project root stays inside after one.
                self.assertIsNone(gate.refusal("cd inside && git log -1"))
                # A git read makes no directory entry, so a cd after one is
                # still read from the disk.
                self.assertIsNone(gate.refusal("git status && cd inside && git log -1"))
                self.assertIsNone(
                    gate.refusal("(cd inside && git log -1); (cd inside && git log -1)")
                )
                self.assertIsNone(gate.refusal('mkdir -p b && cd "$CLAUDE_PROJECT_DIR" && git status'))
                self.assertIsNone(gate.refusal(f"mkdir -p b && cd {root} && git status"))
                # A link with no gated command after it is not this check's.
                self.assertIsNone(gate.refusal("ln -s / t && cd t && ls"))
            finally:
                if saved is None:
                    os.environ.pop("CLAUDE_PROJECT_DIR", None)
                else:
                    os.environ["CLAUDE_PROJECT_DIR"] = saved

    def test_a_link_the_line_made_is_followed_inside_a_quoted_substitution(self) -> None:
        # #972: a double-quoted substitution is read by a nested refusal(),
        # which started again as though nothing had run before it.
        with tempfile.TemporaryDirectory() as root, tempfile.TemporaryDirectory() as outside:
            Path(outside, "x").write_text("")
            Path(outside, ".env").write_text("SECRET=1\n")
            command = f'ln -s {outside} t; x="$(cd t && git diff -- x .env)"; echo "$x"'
            shown = subprocess.run(
                ["bash", "-c", command],
                cwd=root,
                env={**os.environ, "GIT_CEILING_DIRECTORIES": str(Path(root).parent)},
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertIn("+SECRET=1", shown.stdout)
            Path(root, "t").unlink()
            saved = os.environ.get("CLAUDE_PROJECT_DIR")
            os.environ["CLAUDE_PROJECT_DIR"] = root
            try:
                Path(root, "inside").mkdir()
                for command in (
                    'ln -s / t; x="$(cd t && git diff -- x .env)"',
                    'ln -s /tmp t; x="$(cd t && git log -1)"',
                    'ln -s /tmp t; x="$(cd t; git show HEAD)"',
                    'ln -s /tmp t; echo "$(cd t && git log -1)"',
                    'ln -s /tmp t; x=("$(cd t && git log -1)")',
                    'x="$(ln -s /tmp t)"; y="$(cd t && git log -1)"',
                    'x="$(ln -s /tmp t)"; cd t && git log -1',
                ):
                    with self.subTest(command=command):
                        reason = gate.refusal(command)
                        self.assertIsNotNone(reason)
                        self.assertIn("may move the shell out", reason)
                # With nothing run before it, the substitution's cd is still
                # read from the disk.
                self.assertIsNone(gate.refusal('x="$(cd inside && git log -1)"'))
                self.assertIsNone(gate.refusal('echo "$(cd inside && git log -1)"'))
                self.assertIsNone(gate.refusal('git status && x="$(cd inside && git log -1)"'))
            finally:
                if saved is None:
                    os.environ.pop("CLAUDE_PROJECT_DIR", None)
                else:
                    os.environ["CLAUDE_PROJECT_DIR"] = saved

    def test_a_relative_change_after_another_command_leaves(self) -> None:
        def left(words: list[str], changed: bool) -> str | None:
            invocation = gate.command_words([])._replace(words=words, twins=words)
            return gate.directory_change_leaves(invocation, False, {gate.checkout_root()}, changed)

        self.assertIsNone(left(["cd", "tests"], False))
        self.assertEqual(left(["cd", "tests"], True), "cd tests")
        self.assertEqual(left(["cd", "./tests"], True), "cd ./tests")
        self.assertIsNone(left(["cd", gate.checkout_root()], True))

    def test_a_builtin_cd_is_read_as_a_plain_cd(self) -> None:
        # .mutation-survivors.json accepts the builtin check in typed_refusal()
        # as dead because command_words() has already stripped builtin there.
        for words in (
            ["builtin", "cd", "x"],
            ["builtin", "builtin", "cd", "x"],
            ["command", "builtin", "cd", "x"],
            ["env", "builtin", "cd", "x"],
            ["x=1", "builtin", "cd", "x"],
        ):
            with self.subTest(words=words):
                self.assertEqual(gate.command_words(words, words, words).words, ["cd", "x"])
        # So a builtin cd is a directory change, not another command, and a
        # relative cd after it is still read from the disk.
        with tempfile.TemporaryDirectory() as root:
            Path(root, "inside", "sub").mkdir(parents=True)
            saved = os.environ.get("CLAUDE_PROJECT_DIR")
            os.environ["CLAUDE_PROJECT_DIR"] = root
            try:
                self.assertIsNone(gate.refusal("builtin cd inside && cd sub && git log -1"))
                self.assertIn(
                    "may move the shell out",
                    gate.refusal("builtin echo x && cd inside && git log -1"),
                )
            finally:
                if saved is None:
                    os.environ.pop("CLAUDE_PROJECT_DIR", None)
                else:
                    os.environ["CLAUDE_PROJECT_DIR"] = saved


class SessionDirectoryTests(unittest.TestCase):
    """The Bash tool keeps a `cd` from an earlier call and reports where it is
    as the payload's `cwd`. Outside the checkout, git runs outside any
    repository and `git diff -- a b` prints both files (#949)."""

    def decide(self, command: str, cwd: str) -> tuple[int, str]:
        payload = json.dumps(
            {"tool_name": "Bash", "tool_input": {"command": command}, "cwd": cwd}
        )
        saved = os.environ.get("CLAUDE_PROJECT_DIR")
        os.environ["CLAUDE_PROJECT_DIR"] = str(ROOT)
        try:
            return run_main(payload)
        finally:
            if saved is None:
                del os.environ["CLAUDE_PROJECT_DIR"]
            else:
                os.environ["CLAUDE_PROJECT_DIR"] = saved

    def test_git_really_prints_both_files_outside_a_repository(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, "notes.txt").write_text("hello\n")
            Path(tmp, ".env").write_text("SECRET_TOKEN=stand-in-not-a-secret\n")
            result = subprocess.run(
                ["git", "diff", "--", "notes.txt", ".env"],
                cwd=tmp,
                capture_output=True,
                text=True,
                env={**os.environ, "GIT_CEILING_DIRECTORIES": str(Path(tmp).parent)},
            )
            self.assertIn("stand-in-not-a-secret", result.stdout)

    def test_a_gated_command_from_a_directory_outside_the_checkout_is_refused(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            for command in (
                "git diff -- notes.txt .env",
                "git diff -- notes.txt README.md",
                "git log -1",
                "cd \"$CLAUDE_PROJECT_DIR\" && git diff -- notes.txt .env",
                "sh -c 'git diff -- notes.txt .env'",
            ):
                with self.subTest(command=command):
                    code, err = self.decide(command, tmp)
                    self.assertEqual(code, 2)
                    self.assertIn("session's working directory", err)

    def test_a_command_that_gates_nothing_still_runs_from_outside(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            for command in ("cd \"$CLAUDE_PROJECT_DIR\"", "ls", "pwd"):
                with self.subTest(command=command):
                    self.assertEqual(self.decide(command, tmp), (0, ""))

    def test_the_root_and_a_directory_inside_it_are_not_outside(self) -> None:
        for where in (str(ROOT), str(ROOT / "tests")):
            with self.subTest(cwd=where):
                self.assertEqual(self.decide("git diff -- notes.txt README.md", where), (0, ""))

    def test_a_payload_with_no_cwd_is_read_as_before(self) -> None:
        self.assertEqual(run_main(hook_input("git log -1")), (0, ""))

    def test_the_session_directory_does_not_carry_to_the_next_payload(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(self.decide("git log -1", tmp)[0], 2)
        self.assertEqual(run_main(hook_input("git log -1")), (0, ""))


class RefusalTests(unittest.TestCase):
    def test_each_reaching_command_is_refused(self) -> None:
        for command, reach in REFUSED_COMMANDS:
            with self.subTest(command=command):
                self.assertIsNotNone(
                    gate.refusal(command),
                    f"{command!r} is let through, and it {reach}",
                )

    def test_every_refusal_says_which_argument_earned_it(self) -> None:
        # A refusal the model cannot act on gets retried differently rather
        # than reported, so the token has to appear in the reason.
        for command, _ in REFUSED_COMMANDS:
            if "unterminated" in command:
                continue
            with self.subTest(command=command):
                reason = gate.refusal(command)
                self.assertTrue(reason)
                # An environment prefix is named by its variable, not by the
                # value assigned to it, so both spellings count as naming it.
                # A process substitution reaches the hook as its opening `<(`
                # or `>(` alone, since shlex breaks the word there, so that
                # opening is how the refusal names it. A quoted word is
                # named by its text, without the quote marks.
                words = [
                    part
                    for word in command.split()
                    if word not in {"git", "&&", "|"}
                    for part in (word, word.split("=", 1)[0], word[:2], word.strip("'\""))
                ]
                self.assertTrue(
                    any(word in reason for word in words),
                    f"the refusal of {command!r} names none of its arguments: {reason}",
                )

    def test_an_extglob_refusal_names_the_group_it_read_as_a_wildcard(self) -> None:
        # The group is named as typed, opener included, and cut to 37
        # characters and an ellipsis past 40, so a long one does not bury
        # the reason.
        reason = gate.refusal("shopt -s extglob\n/usr/bin/g@(i)t diff /dev/null ./.env")
        self.assertIn("@(i) is an extglob pattern", reason)
        for length, shown in ((40, None), (41, 37)):
            group = "@(" + "x" * (length - 3) + ")"
            with self.subTest(length=length):
                reason = gate.refusal(f"/usr/bin/{group} diff /dev/null ./.env")
                written = group if shown is None else group[:shown] + "..."
                self.assertIn(f" {written} is an extglob pattern", " " + reason)

    def test_a_command_string_that_cannot_be_split_spells_no_name(self) -> None:
        # raw_words() refuses a string holding its own stand-in character;
        # the flattened reading of it is refused the same way, and neither
        # raises out of the check.
        text = "/usr/bin/g@(i)t diff /dev/null ./.env " + gate.STAND_IN
        self.assertFalse(gate.spells_a_gated_name(text))

    def test_ordinary_commands_pass_through(self) -> None:
        for command in ALLOWED_COMMANDS:
            with self.subTest(command=command):
                self.assertIsNone(
                    gate.refusal(command),
                    f"{command!r} is refused; a gate that blocks ordinary work gets removed",
                )

    def test_every_allow_rule_with_arguments_is_refused_a_writing_redirection(self) -> None:
        # The list of gated commands lives in the hook; this is what keeps it
        # from drifting. Deriving the commands from the settings file rather
        # than restating them means a rule added there with a trailing `:*`
        # fails here until the hook lists it. The git rows are the hook's
        # first half; the rows with no `:*` need no entry, because a
        # redirection makes the string match none of them and Claude Code
        # prompts -- `test_ordinary_commands_pass_through` holds that half
        # with `ruff check >cosign.pub`.
        allow = json.loads(SETTINGS.read_text(encoding="utf-8"))["permissions"]["allow"]
        prefixes = [
            rule[len("Bash(") : -len(":*)")]
            for rule in allow
            if rule.startswith("Bash(") and rule.endswith(":*)")
        ]
        gated = [prefix for prefix in prefixes if not prefix.startswith("git ")]
        self.assertEqual(
            sorted(prefix.split()[1] for prefix in prefixes if prefix.startswith("git ")),
            sorted(gate.ALLOWED_GIT_SUBCOMMANDS),
            "ALLOWED_GIT_SUBCOMMANDS and the `git <name>:*` allow rows of "
            ".claude/settings.json disagree",
        )
        self.assertGreaterEqual(len(gated), 13, gated)
        self.assertEqual(
            sorted(tuple(prefix.split()) for prefix in gated),
            sorted(gate.GATED_PREFIXES),
            "GATED_PREFIXES and the `:*` allow rows of .claude/settings.json disagree",
        )
        for prefix in gated:
            command = f"{prefix} >cosign.pub"
            with self.subTest(command=command):
                reason = gate.refusal(command)
                self.assertIsNotNone(reason, f"{command!r} was not refused")
                self.assertIn(">cosign.pub", reason or "")
                self.assertIn(prefix, reason or "")

    def test_a_refused_git_form_on_a_later_line_is_refused(self) -> None:
        # bash ends a command at an unquoted newline as it does at `;`, so
        # the second line is a git command of its own. The lexer used to
        # read the newline as a blank and hand the git words to the first
        # line's command as arguments, where no git check looked (#569).
        # Every allow row is a first line, since each is a command the
        # session runs without a prompt and a multi-line string can open with.
        allow = json.loads(SETTINGS.read_text(encoding="utf-8"))["permissions"]["allow"]
        first_lines = [
            rule[len("Bash(") : -len(")")].removesuffix(":*")
            for rule in allow
            if rule.startswith("Bash(") and rule.endswith(")")
        ]
        self.assertGreaterEqual(len(first_lines), 20, first_lines)
        refused = (
            "git diff --no-index /dev/null ./cosign.key",
            "git log --output=/tmp/out -1",
            "git diff --ext-diff",
        )
        for first in first_lines:
            for form in refused:
                for separator in ("\n", ";\n", "\n\n", " &&\n"):
                    command = f"{first}{separator}{form}"
                    with self.subTest(command=command):
                        self.assertIsNotNone(gate.refusal(command), f"{command!r} was not refused")

    def test_a_quoted_newline_stays_inside_its_word(self) -> None:
        # Inside quotes bash keeps a newline as a character of the word, so
        # what follows it is text handed to the command, not a command.
        for command in (
            "echo 'a\ngit diff --no-index /dev/null ./cosign.key'",
            'echo "a\ngit diff --no-index /dev/null ./cosign.key"',
        ):
            with self.subTest(command=command):
                self.assertEqual(
                    gate.tokenize(command), ["echo", "a\ngit diff --no-index /dev/null ./cosign.key"]
                )
                self.assertIsNone(gate.refusal(command))

    def test_a_newline_glued_to_punctuation_is_a_separator_of_its_own(self) -> None:
        for command, tokens in (
            ("echo a;\ngit log", ["echo", "a", ";", "\n", "git", "log"]),
            ("git log |\n\nhead", ["git", "log", "|", "\n", "\n", "head"]),
            ("x=$(\ngit log\n);", ["x=$", "(", "\n", "git", "log", "\n", ")", ";"]),
        ):
            with self.subTest(command=command):
                self.assertEqual(gate.tokenize(command), tokens)
                self.assertEqual(gate.tokenize(gate.mask_quotes_stripped(command)), tokens)

    def test_no_allow_rule_runs_bash(self) -> None:
        # `bash -n` is not safe to allow without rules of its own (#452): -n
        # stops bash running a script, not printing it, so
        # `bash -n -v ./cosign.key` prints the key, -o history and -i copy
        # it into ~/.bash_history, and a syntax error prints its line. This
        # hook carries none of those rules, because no row here runs bash and
        # each of those spellings prompts. A row that did would pass the test
        # above as soon as GATED_PREFIXES listed it, with none of them, so it
        # fails here until they are added.
        allow = json.loads(SETTINGS.read_text(encoding="utf-8"))["permissions"]["allow"]
        shells = [
            rule
            for rule in allow
            if rule.startswith("Bash(")
            and re.split(r"[\s:*)]", rule[len("Bash(") :], maxsplit=1)[0].rsplit("/", 1)[-1]
            in {"bash", "sh"}
        ]
        self.assertEqual(
            shells,
            [],
            "an allow row runs a shell; add bash -n option and operand rules to "
            "this hook before allowing it",
        )

    def test_no_allow_rule_reaches_a_redirection_written_after_a_group(self) -> None:
        # `(git diff HEAD) >cosign.pub` and `{ git log --stdin; } <.env` write
        # and read the same files as the refused `git diff HEAD >cosign.pub`
        # and `git log --stdin <cosign.key`, with the redirection standing
        # outside the git command (issue #453). The hook charges it to the
        # gated commands inside the group since #1019, because bypass and
        # auto modes prompt for nothing (#772); this test stays as the second
        # line in the default mode. Nothing here reaches those strings:
        # Claude Code asks before it runs any command that contains a
        # subshell or a brace group, whatever the allow rows say about the
        # command inside ("Contains subshell", "Contains compound_statement").
        # Checked on 2.1.273 and 2.1.280 with `Bash(git diff:*)` and
        # `Bash(git log:*)` allowed, in the default and acceptEdits modes; the
        # `if`, `for`, `while` and function forms were asked the same way
        # ("Contains if_statement" and so on). The one way such a string ran
        # with no prompt was a row that names the grouped string itself
        # (`Bash({ git diff HEAD; } >out3.txt)` ran exactly that string), or a
        # row that allows everything (`Bash`, `Bash(*)`). A wildcard row whose
        # fixed part opens a compound (`Bash(if true:*)`) matches such a string
        # the same way. This fails if a row like that is added;
        # reaches_a_group() says what counts (#455).
        allow = json.loads(SETTINGS.read_text(encoding="utf-8"))["permissions"]["allow"]
        patterns = {rule: rule[len("Bash(") : -1] for rule in allow if rule.startswith("Bash(")}
        self.assertTrue(patterns)
        reaching = [rule for rule in allow if rule == "Bash"] + [
            rule for rule, pattern in patterns.items() if reaches_a_group(pattern)
        ]
        self.assertEqual(
            reaching,
            [],
            f"{reaching} can let a command that contains a subshell, a brace group or an "
            "if/for/while compound run with no prompt in the default mode, and the hook's "
            "grouped_redirection() is then the only thing between a redirection written "
            "after the group and the command inside it. Check that it reads the new row's "
            "shape before adding the row.",
        )

    def test_a_redirection_after_a_group_is_charged_to_the_gated_command_inside(self) -> None:
        # grouped_redirection() keeps a stack of open groups, so the closer a
        # redirection follows is matched to the group it ends, and a gated
        # command in another group, or in a substitution, is not charged to
        # it (#1019).
        def charge(command: str) -> tuple[str, str, str, str] | None:
            return gate.grouped_redirection(
                gate.tokenize(command),
                gate.tokenize(gate.mask_quotes_stripped(command)),
                gate.raw_words(command),
            )

        for command, expected in (
            ("{ git diff HEAD; } >.env", ("write", ">.env", "}", "git")),
            ("( git diff HEAD ) >.env", ("write", ">.env", ")", "git")),
            ("if true; then git log --stdin; fi <.env", ("read", "<.env", "fi", "git")),
            ("for i in 1; do podman images; done 2>x", ("write", "2>x", "done", "podman images")),
            ("case x in x) git diff HEAD;; esac >.env", ("write", ">.env", "esac", "git")),
            ("{ { echo; }; git log -1; } >.env", ("write", ">.env", "}", "git")),
            ("{ git log -1; }; { echo hi; } >out.txt", None),
            ("{ echo hi; } >out.txt; git log -1", None),
            ("{ git log -1; } 2>&1", None),
            ("{ hadolint Containerfile; } <.env", ("read", "<.env", "}", "hadolint")),
            ("{ git show HEAD; } >.env", None),
            ("cat <(git log -1) >out", None),
            ("echo $(git log -1) >out", None),
            ('echo "(" git log -1 ")" >out', None),
            # The group read off the top of the stack, where a case pattern,
            # a clause, a subshell or a substitution leaves a command name's
            # place, and a redirection inside the group skipped whole (#1022).
            ("case x in (x) ( git log -1 ) <.env;; esac", ("read", "<.env", ")", "git")),
            ("{ ( git log -1 ) >.env; }", ("write", ">.env", ")", "git")),
            ("case x in x) echo;;& y) ( git log -1 ) <.env;; esac", ("read", "<.env", ")", "git")),
            ("( { git log -1; } <.env )", ("read", "<.env", "}", "git")),
            ("cat <( { git log -1; } <.env )", ("read", "<.env", "}", "git")),
            ("case x in x) { git log -1; } <.env;; esac", ("read", "<.env", "}", "git")),
            ("case x in x) echo; ( git log -1 ) >.env;; esac", ("write", ">.env", ")", "git")),
            ("{ git log -1 >x; } >.env", ("write", ">.env", "}", "git")),
            ("exec 3>&1; { git log -1; } <.env", ("read", "<.env", "}", "git")),
            ("( { git log -1; } ) <.env", ("read", "<.env", ")", "git")),
            # `coproc`, with or without a NAME, leaves the group in a
            # command name's place (#1021).
            ("coproc { git diff HEAD; } >.env", ("write", ">.env", "}", "git")),
            ("coproc { git log --stdin; } <.env", ("read", "<.env", "}", "git")),
            ("coproc NAME { git diff HEAD; } >.env", ("write", ">.env", "}", "git")),
            ("coproc NAME ( git log --stdin ) <.env", ("read", "<.env", ")", "git")),
            ("coproc NAME while true; do git diff HEAD; done >.env", ("write", ">.env", "done", "git")),
            ("coproc { echo hi; } >out.txt; git log -1", None),
            # A call of a function whose body runs a gated command is charged
            # with that command, through a second function defined later
            # too (#1045).
            ("f() { git diff HEAD; }; f >.env", ("call write", ">.env", "f", "git")),
            ("function f { git diff HEAD; }; f >.env", ("call write", ">.env", "f", "git")),
            ("function f() ( git log --stdin ); f <.env", ("call read", "<.env", "f", "git")),
            ("f() { git log --stdin; }; f <.env", ("call read", "<.env", "f", "git")),
            ("f() { g; }; g() { git diff HEAD; }; f >.env", ("call write", ">.env", "f", "git")),
            ("f() { podman images; }; f 2>x", ("call write", "2>x", "f", "podman images")),
            # A function whose body is a compound command rather than a
            # brace group is a function all the same.
            ("f() if true; then git diff HEAD; fi; f >.env", ("call write", ">.env", "f", "git")),
            ("function f while true; do git log --stdin; done; f <.env", ("call read", "<.env", "f", "git")),
            ("f() if true; then git diff HEAD; fi; f", None),
            ("f() if true; then echo hi; fi; f >out", None),
            ("f() { git diff HEAD; }; { f; } >.env", ("write", ">.env", "}", "git")),
            ("f() { git diff HEAD; } >.env", ("write", ">.env", "}", "git")),
            ("f() { echo hi; }; f >out", None),
            ("f() { git diff HEAD; }; f", None),
            ("f() { git diff HEAD; }; f 2>&1", None),
            ("f() { git log --stdin; }; f </dev/null", None),
            ("f() { git log -1; }; g >out", None),
            # An eval is a group of the commands its text runs: a
            # redirection written on it is charged with them, and a call in
            # its text of a function defined before it is read as a typed
            # one (#1050).
            ("eval git diff HEAD >.env", ("eval write", ">.env", "eval", "git")),
            ("eval 'git diff HEAD' >.env", ("eval write", ">.env", "eval", "git")),
            ("eval 'git log --stdin' <.env", ("eval read", "<.env", "eval", "git")),
            ("eval \"eval 'git diff HEAD'\" >.env", ("eval write", ">.env", "eval", "git")),
            ("f() { git diff HEAD; }; eval f >.env", ("eval write", ">.env", "eval", "git")),
            ("f() { git diff HEAD; }; eval 'f >.env'", ("call write", ">.env", "f", "git")),
            ("f() { git log --stdin; }; eval 'f <.env'", ("call read", "<.env", "f", "git")),
            ("{ eval 'git diff HEAD'; } >.env", ("write", ">.env", "}", "git")),
            ("f() { eval 'git diff HEAD'; }; f >.env", ("call write", ">.env", "f", "git")),
            ("eval 'git diff HEAD' 2>&1", None),
            ("eval 'git log --stdin' </dev/null", None),
            ("eval echo hi >out", None),
            ("f() { echo hi; }; eval 'f >out'", None),
            ("eval 'git diff HEAD'", None),
            # A function defined in an eval's text is defined in this shell,
            # so a call of it after the eval is charged as a typed one is
            # (#1052).
            ("eval 'f() { git diff HEAD; }'; f >.env", ("call write", ">.env", "f", "git")),
            ("eval 'f() { git log --stdin; }'; f <.env", ("call read", "<.env", "f", "git")),
            ("eval 'f() { git diff HEAD; }'; eval f >.env", ("eval write", ">.env", "eval", "git")),
            ("eval 'g() { git diff HEAD; }'; f() { g; }; f >.env", ("call write", ">.env", "f", "git")),
            ("eval 'f() { git diff HEAD; }'; f 2>&1", None),
            ("eval 'f() { echo hi; }'; f >out", None),
            # A group is charged through an eval in it that calls a gated
            # function; a quoted `}` in eval text does not end the body it
            # sits in, since eval text is read with its quotes; and a body
            # that runs only a command held to the write rule leaves its
            # call free to read a file on standard input.
            ("f() { git diff HEAD; }; { eval f; } >.env", ("write", ">.env", "}", "git")),
            ("eval \"f() { true; '}'; git diff HEAD; }\"; f >.env", ("call write", ">.env", "f", "git")),
            ("f() { podman ps; }; f <.env", None),
            # A chain of functions defined inside one eval's text takes one
            # outer token however long it is, so the passes that resolve a
            # link each must not stop at the token count (#1053).
            (
                "eval 'f1() { git diff HEAD; }; f2() { f1; }; f3() { f2; }; f4() { f3; }; f5() { f4; }; f6() { f5; }; f7() { f6; }; f8() { f7; }; f9() { f8; }; f10() { f9; }'; f10 >.env",
                ("call write", ">.env", "f10", "git"),
            ),
        ):
            with self.subTest(command=command):
                self.assertEqual(charge(command), expected)

    def test_a_function_call_refusal_names_the_function(self) -> None:
        # A redirection on a function call is not written after a closer, so
        # the reason names the call and the command its body runs (#1045).
        reason = gate.refusal("f() { git diff HEAD; }; f >.env") or ""
        self.assertIn("a call of the shell function `f`", reason)
        self.assertIn("runs `git`", reason)

    def test_a_function_call_refusal_gives_the_reason_for_its_kind(self) -> None:
        # A write on a call is refused for truncating the file and a read for
        # handing it to the body on standard input, as the group reasons are;
        # the write wording on a read points the model at the wrong fix (#1045).
        written = gate.refusal("f() { git diff HEAD; }; f >.env") or ""
        read = gate.refusal("f() { git log --stdin; }; f <.env") or ""
        self.assertIn("opens the file for writing", written)
        self.assertNotIn("on standard input", written)
        self.assertIn("on standard input", read)
        self.assertNotIn("truncates", read)
        self.assertNotIn("opens the file for writing", read)

    def test_an_eval_redirection_refusal_gives_the_reason_for_its_kind(self) -> None:
        # A redirection written on eval is refused for what the commands its
        # text runs would do with it, with the reason for its kind (#1050).
        written = gate.refusal("eval git diff HEAD >.env") or ""
        read = gate.refusal("eval 'git log --stdin' <.env") or ""
        self.assertIn("written on an eval whose text runs `git`", written)
        self.assertIn("truncates", written)
        self.assertNotIn("on standard input", written)
        self.assertIn("written on an eval whose text runs `git`", read)
        self.assertIn("on standard input", read)
        self.assertNotIn("truncates", read)

    def test_a_grouped_refusal_gives_the_reason_for_its_kind(self) -> None:
        # A write after a group is refused for truncating the file and a read
        # for handing it to the command on standard input; the other reason
        # points the model at the wrong thing to change (#1022).
        written = gate.refusal("{ git diff HEAD; } >cosign.pub") or ""
        read = gate.refusal("{ git log --stdin; } <.env") or ""
        self.assertIn("opens the file for writing", written)
        self.assertNotIn("on standard input", written)
        self.assertIn("on standard input", read)
        self.assertNotIn("opens the file for writing", read)

    def test_an_exec_input_redirection_is_charged_to_a_gated_reader(self) -> None:
        # An `exec` with no command opens its redirections for the shell
        # itself, so a later gated reader in the same string inherits the
        # file on standard input or on the descriptor it names (#1024).
        def charge(command: str) -> tuple[str, str] | None:
            return gate.exec_reading_redirection(
                gate.tokenize(command),
                gate.tokenize(gate.mask_quotes_stripped(command)),
                gate.raw_words(command),
            )

        for command, expected in (
            ("exec <.env; git log --stdin", ("<.env", "git")),
            ("exec 0<.env; git log --stdin", ("0<.env", "git")),
            ("exec 3<.env; git log --stdin <&3", ("3<.env", "git")),
            ("{ exec <.env; git log --stdin; }", ("<.env", "git")),
            ("command exec <.env; git log --stdin", ("<.env", "git")),
            ("builtin exec 3<>cosign.key; git log --stdin <&3", ("3<>cosign.key", "git")),
            ("exec <../x; shellcheck -", ("<../x", "shellcheck")),
            ("X=.env; exec <$X; git log --stdin", ("<$X", "git")),
            ("exec <$(printf .env); git log --stdin", ("<$", "git")),
            ("exec <`printf .env`; git log --stdin", ("<`printf", "git")),
            ("exec -a x <.env; git log --stdin", ("<.env", "git")),
            ("exec -a x 3<cosign.key; git log --stdin <&3", ("3<cosign.key", "git")),
            ("exec -a x git log --stdin <.env", ("<.env", "git")),
            ("exec $X <.env; git log --stdin", ("<.env", "git")),
            ("exec $(true) <.env; git log --stdin", ("<.env", "git")),
            ("exec `true` <.env; git log --stdin", ("<.env", "git")),
            ("$X exec <.env; git log --stdin", ("<.env", "git")),
            ("exec $X <revs.txt; git log --stdin", None),
            ('exec <<<"$(<.env)"; git log --stdin', ("<<<$(<.env)", "git")),
            ("exec <<<$(cat .env); git log --stdin", ("<<<$", "git")),
            ('exec <<<"$X"; git log --stdin', ("<<<$X", "git")),
            ("exec 3< <(cat .env); git log --stdin <&3", ("3<<(", "git")),
            ("exec < <(cat .env); git log --stdin", ("<<(", "git")),
            ("exec 3<> <(cat .env); git log --stdin <&3", ("3<><(", "git")),
            ("exec <<<hi; git log --stdin", None),
            ("exec <<<'$X'; git log --stdin", None),
            ('exec <<<"$(<.env)"; echo hi', None),
            ("exec 3< <(cat .env); echo hi", None),
            ("exec </dev/null; git log --stdin", None),
            ("exec <revs.txt; git log --stdin", None),
            ("exec <.env; echo hi", None),
            ("exec cat <.env; git log -1", ("<.env", "git")),
            ("shopt -s execfail; exec nosuchcmd <.env; git log --stdin", ("<.env", "git")),
            ('shopt -s execfail; exec "" <.env; git log --stdin', ("<.env", "git")),
            ("exec cat <revs.txt; git log -1", None),
            ("exec >out.txt; git log -1", None),
            ("exec <.env; hadolint Containerfile", ("<.env", "hadolint")),
            ("eval 'exec <.env'; git log --stdin", ("<.env", "git")),
            ("eval exec '<.env'; git log --stdin", ("<.env", "git")),
            ("eval \"eval 'exec 3<cosign.key'\"; git log --stdin <&3", ("3<cosign.key", "git")),
            ("eval 'exec <.env'; echo hi", None),
            ("eval 'exec <revs.txt'; git log --stdin", None),
            ("trap 'exec <.env' DEBUG; git log --stdin", ("<.env", "git")),
            ("trap 'exec <.env' RETURN; git log --stdin", ("<.env", "git")),
            ("trap -- 'exec <.env' DEBUG; git log --stdin", ("<.env", "git")),
            ("builtin trap 'exec <.env' DEBUG; git log --stdin", ("<.env", "git")),
            ("trap \"eval 'exec <.env'\" DEBUG; git log --stdin", ("<.env", "git")),
            ("trap 'exec <revs.txt' DEBUG; git log --stdin", None),
            ("trap 'exec <.env' DEBUG; echo hi", None),
            ("trap 'echo hi' DEBUG; git log --stdin", None),
            ("exec <.env; bash -c 'git log --stdin'", ("<.env", "git")),
            ("exec <.env; sh -c 'git log --stdin'", ("<.env", "git")),
            ("exec <.env; script -qc 'git log --stdin' /dev/null", ("<.env", "git")),
            ("exec <.env; timeout 5 bash -c 'git log --stdin'", ("<.env", "git")),
            ("exec <.env; bash -c \"bash -c 'git log --stdin'\"", ("<.env", "git")),
            ("eval 'exec <.env'; bash -c 'git log --stdin'", ("<.env", "git")),
            ("exec <.env; bash -c 'echo hi'", None),
            ("exec <.env; echo 'git log --stdin'", None),
            ("exec <revs.txt; bash -c 'git log --stdin'", None),
            # An exec inside a child shell string ends with the child: it
            # opens nothing for the commands after it.
            ("bash -c 'exec <.env'; git log --stdin", None),
            # Eval text whose quoting cannot be matched to its words is left
            # to the refusal of its own (typed_refusal), not read as a scope.
            ("eval \"echo ');'; exec <.env\"; git log --stdin", None),
        ):
            with self.subTest(command=command):
                self.assertEqual(charge(command), expected)
        self.assertIn("exec that may keep the shell", gate.refusal("exec <.env; git log --stdin") or "")

    def test_a_trap_action_and_a_shell_string_are_read_as_scopes(self) -> None:
        # A trap action runs in this shell, so an exec there opens its file for
        # the commands after it; a command string handed to a child shell is a
        # reader scope only, since the child inherits the descriptors (#1024).
        self.assertIsNone(gate.text_scope("echo '"))
        self.assertIsNone(gate.text_scope("echo ');'; exec <.env"))
        self.assertIsNotNone(gate.text_scope("exec <.env; git log --stdin"))
        for words, expected in (
            (["trap"], None),
            (["trap", "--"], None),
            (["trap", "-p", "x"], "x"),
            (["trap", "--", "a", "INT"], "a"),
            (["trap", "exec <.env", "DEBUG"], "exec <.env"),
            (["echo", "trap"], None),
        ):
            with self.subTest(words=words):
                self.assertEqual(gate.trap_text(words), expected)

        def nested(depth: int) -> str:
            command = "exec <.env"
            for _ in range(depth):
                command = "trap " + shlex.quote(command) + " DEBUG"
            return command + "; git log --stdin"

        self.assertIn("exec that may keep the shell", gate.refusal(nested(7)) or "")
        with self.assertRaises(gate.OverBudget):
            gate.refusal(nested(gate.EVAL_DEPTH_LIMIT))
        # The same text twice is read once, and the reader search still finds git.
        self.assertIsNone(
            gate.refusal("trap 'exec <revs.txt' DEBUG; trap 'exec <revs.txt' RETURN; git log --stdin")
        )
        self.assertIn(
            "exec that may keep the shell",
            gate.refusal("trap 'exec <.env' DEBUG; trap 'exec <.env' DEBUG; bash -c 'git log --stdin'") or "",
        )

    def test_the_group_check_tells_grouped_rows_from_plain_ones(self) -> None:
        for pattern in GROUP_REACHING_PATTERNS:
            with self.subTest(pattern=pattern):
                self.assertTrue(reaches_a_group(pattern), "a row that reaches a group went unseen")
        for pattern in GROUP_PLAIN_PATTERNS:
            with self.subTest(pattern=pattern):
                self.assertFalse(reaches_a_group(pattern), "a plain row was taken for a group")

    def test_the_command_words_are_read_past_redirections_and_prefixes(self) -> None:
        # command_words() is the one walk both halves of the hook read, so it
        # has to step over a redirection wherever bash lets it stand, and over
        # an assignment or a keyword before the name, or the prefix is missed
        # and the write goes through.
        for segment, words in (
            (["shellcheck", "x", ">", "out"], ["shellcheck", "x"]),
            ([">", "out", "shellcheck", "x"], ["shellcheck", "x"]),
            (["2", ">", "err", "podman", "images"], ["podman", "images"]),
            (["{fd}", ">", "out", "podman", "images"], ["podman", "images"]),
            (["FOO=bar", "shellcheck", "x", ">", "out"], ["shellcheck", "x"]),
            (["time", "shellcheck", "x"], ["shellcheck", "x"]),
            (["command", "podman", ">", "out", "images"], ["podman", "images"]),
            (["/usr/bin/shellcheck", "x"], ["shellcheck", "x"]),
            (["python3", "maintenance_audit.py", ">", "o", "--skip-upstream"], ["python3", "maintenance_audit.py", "--skip-upstream"]),
            (["env", "-i", "shellcheck", "x"], ["-i", "shellcheck", "x"]),
            ([">", "`printf", "cosign.pub`", "shellcheck", "x"], ["shellcheck", "x"]),
            ([">", "`x`", "shellcheck", "x"], ["shellcheck", "x"]),
            # `coproc` is a reserved word in front of the command, and the
            # NAME after it is stepped over only before a compound command
            # (#1021).
            (["coproc", "git", "diff", "HEAD"], ["git", "diff", "HEAD"]),
            (["coproc", "NAME", "while", "git", "log", "-1"], ["git", "log", "-1"]),
            (["coproc", "NAME", "if", "git", "log", "-1"], ["git", "log", "-1"]),
            (["coproc", "NAME", "x"], ["NAME", "x"]),
            (["coproc", "NAME"], ["NAME"]),
        ):
            with self.subTest(segment=segment):
                self.assertEqual(gate.command_words(segment)[0], words)
        def prefix_of(segment: list[str]) -> tuple[str, ...] | None:
            return gate.gated_prefix(gate.command_words(segment))

        self.assertEqual(prefix_of(["podman", ">", "o", "image", "exists", "x"]), ("podman", "image", "exists"))
        self.assertEqual(prefix_of(["command", "-p", "/usr/bin/shellcheck", "x"]), ("shellcheck",))
        self.assertIsNone(prefix_of(["podman", "rmi", "x", ">", "o"]))
        self.assertIsNone(prefix_of(["python3", "maintenance_audit.py", ">", "o"]))
        self.assertIsNone(prefix_of(["echo", "shellcheck", "x"]))

    def test_the_same_walk_finds_git_behind_a_path_or_a_wrapper(self) -> None:
        # git_arguments() and gated_prefix() read the same Invocation, which
        # is what stops `env git diff --no-index a b` from being a git
        # invocation to neither of them. The arguments come back without the
        # shell's own words, so an input redirection's target is not read as
        # an operand.
        for segment, arguments in (
            (["git", "diff", "HEAD"], ["diff", "HEAD"]),
            (["/usr/bin/git", "diff"], ["diff"]),
            ([">", "out", "git", "diff"], ["diff"]),
            (["env", "git", "diff", "--no-index", "a", "b"], ["diff", "--no-index", "a", "b"]),
            (["env", "-i", "git", "log", "-1"], ["log", "-1"]),
            (["nice", "-n", "10", "git", "diff"], ["diff"]),
            (["timeout", "5", "git", "diff"], ["diff"]),
            (["git", "diff", "HEAD", "<", "/dev/null"], ["diff", "HEAD"]),
        ):
            with self.subTest(segment=segment):
                self.assertEqual(gate.git_arguments(gate.command_words(segment)), arguments)
        for segment in (["echo", "git", "diff"], ["shellcheck", "x"], [">", "out"]):
            with self.subTest(segment=segment):
                self.assertIsNone(gate.git_arguments(gate.command_words(segment)))

    def test_a_comment_is_dropped_only_where_bash_drops_it(self) -> None:
        # A `#` that begins a word after whitespace starts a comment; one
        # inside a word or straight after an operator is kept, and a quoted
        # one is a literal. A comment ends at the newline, so the command on
        # the next line is still read.
        for command, stripped in (
            ("shellcheck x # out > f", "shellcheck x "),
            ("# only a comment", ""),
            ("shellcheck x #c\nhadolint y >o", "shellcheck x \nhadolint y >o"),
            ("git diff HEAD^#x", "git diff HEAD^#x"),
            ("echo x;#c >o", "echo x;#c >o"),
            ("shellcheck '#' >o", "shellcheck '#' >o"),
            ('echo "a # b"', 'echo "a # b"'),
            # The text of a comment opens no quote and joins no line.
            ("# don't\ngit log -1", "\ngit log -1"),
            ('git log # a "b\ngit diff', "git log \ngit diff"),
            ("# x \\\ngit diff", "\ngit diff"),
            # A continuation outside a comment is no character of its own:
            # the `#` after it begins a word only if one ended before it.
            ("echo \\\n# don't\ngit diff", "echo \\\n\ngit diff"),
            ("echo x\\\n#y", "echo x\\\n#y"),
            ("echo \\ #x", "echo \\ #x"),
            # Quotes are walked as bash walks them, so a `#` in one is kept.
            ('echo "a \\" # b"', 'echo "a \\" # b"'),
            ("echo 'a\\' # b", "echo 'a\\' "),
            ("echo $'a\\' # b'", "echo $'a\\' # b'"),
            ("echo $$'a\\' # b", "echo $$'a\\' "),
            ("echo $$$'a\\' # b'", "echo $$$'a\\' # b'"),
            ("echo \\$'a\\' # b", "echo \\$'a\\' "),
            ("echo $'a' # b", "echo $'a' "),
            # Inside `${...}` a `#` after a space is part of the expansion,
            # and the comment after a closed one, nested or not, is dropped.
            ("echo ${x:- #y}", "echo ${x:- #y}"),
            ("echo ${x} # c", "echo ${x} "),
            ("echo ${a:-${b}} # c", "echo ${a:-${b}} "),
            ("echo ${a:-${b} #c}", "echo ${a:-${b} #c}"),
            # A backslash at the very end has no character after it to read.
            ("echo \\", "echo \\"),
        ):
            with self.subTest(command=command):
                self.assertEqual(gate.strip_comments(command), stripped)
        for command in (
            "# don't\ngit diff --output=x",
            '# a "b\ngit diff --output=x',
            "git status # it's\ngit diff --output=x",
            "# x \\\ngit diff --output=x",
            "git status # x \\\ngit diff --output=x",
            "# don't\n(( PATH = 1 ))\ngit log -1",
            "echo $$'a\\' 'b # c'; git diff --output=x",
            'bash -c "# don\'t\ngit diff --output=x"',
        ):
            with self.subTest(command=command):
                self.assertIsNotNone(gate.refusal(command))
        for command in ("# don't\ngit log -1", "git log -1 # it's fine"):
            with self.subTest(command=command):
                self.assertIsNone(gate.refusal(command))
        self.assertIsNotNone(gate.refusal("shellcheck x #c\nhadolint y >o"))
        self.assertIsNotNone(gate.refusal("git diff --stat#x /etc/passwd /dev/null"))

    def test_a_redirection_is_refused_for_what_the_shell_opens(self) -> None:
        # The rule is the operator and the target's shape. Every operator with
        # a `>` in it opens its target for writing, `<>` included; `>&` does
        # too unless the target names a descriptor; the input forms open
        # nothing for writing.
        for operator, target in (
            (">", "cosign.pub"),
            (">>", "out"),
            (">|", "x"),
            ("&>", "/dev/null"),
            ("&>>", "log"),
            (">&", "cosign.pub"),
            ("<>", "cosign.pub"),
        ):
            with self.subTest(operator=operator, target=target):
                self.assertTrue(gate.redirection_writes_a_path(operator, target))
        for operator, target in (
            (">&", "1"),
            (">&", "2"),
            (">&", "-"),
            ("<", "/dev/null"),
            ("<<", "EOF"),
            ("<<<", "x"),
            ("<&", "0"),
        ):
            with self.subTest(operator=operator, target=target):
                self.assertFalse(gate.redirection_writes_a_path(operator, target))

    def test_a_redirection_before_the_command_does_not_hide_the_command(self) -> None:
        # command_words() has to see past a redirection, its target and a
        # descriptor to the word that names the command, or every other
        # refusal is skipped for the segment.
        for segment, words in (
            ([">", "cosign.pub", "git", "diff", "HEAD"], ["git", "diff", "HEAD"]),
            (["2", ">", "err", "git", "log", "-1"], ["git", "log", "-1"]),
            (["{fd}", ">", "err", "git", "log", "-1"], ["git", "log", "-1"]),
            ([">", "$", "git", "diff", "HEAD"], ["git", "diff", "HEAD"]),
            ([">", "`printf", "cosign.pub`", "git", "diff", "HEAD"], ["git", "diff", "HEAD"]),
            ([">", "`x`", "git", "diff", "HEAD"], ["git", "diff", "HEAD"]),
            (["FOO=bar", ">", "out", "git", "diff"], ["git", "diff"]),
            (["FOO+=bar", ">", "out", "git", "diff"], ["git", "diff"]),
            (["<", "/dev/null", "git", "diff"], ["git", "diff"]),
            ([">&", "2", "git", "diff"], ["git", "diff"]),
            (["git", "diff", ">", "out"], ["git", "diff"]),
            ([">", "out", "echo", "x"], ["echo", "x"]),
        ):
            with self.subTest(segment=segment):
                self.assertEqual(gate.command_words(segment).words, words)
        # Both of bash's assignment operators are the environment rather than
        # the name: reading `FOO+=bar` as a command left `git` an argument of
        # it, and every other check in the segment unrun.
        self.assertEqual(gate.command_words(["FOO=bar", "git", "diff"]).assignments, ["FOO"])
        self.assertEqual(gate.command_words(["FOO+=bar", "git", "diff"]).assignments, ["FOO"])
        self.assertEqual(gate.command_words(["git", "diff"]).assignments, [])

    def test_a_reserved_word_is_not_the_name_of_the_command(self) -> None:
        # Read as the name, `if` hid the cd, unset or env -i after it.
        for segment, words in (
            (["if", "cd", "/tmp"], ["cd", "/tmp"]),
            (["if", "!", "cd", "/tmp"], ["cd", "/tmp"]),
            (["do", "FOO=bar", "time", "git", "diff"], ["git", "diff"]),
            # Only in front of the name: an operand is kept.
            (["echo", "if", "cd"], ["echo", "if", "cd"]),
            # A `for` names its variable, so it stays the name.
            (["for", "HOME", "in", "x"], ["for", "HOME", "in", "x"]),
            (["if"], []),
        ):
            with self.subTest(segment=segment):
                self.assertEqual(gate.command_words(segment).words, words)
        # A quoted reserved word is an ordinary name to bash.
        segment = ["if", "cd", "/tmp"]
        self.assertEqual(gate.command_words(segment, segment, ["'if'", "cd", "/tmp"]).words, segment)

    def test_a_quoted_separator_is_a_word_of_its_command(self) -> None:
        # shlex hands back the same `;` for `';'` and `;`, and bash treats
        # only the second as a separator. The masked copy tells them apart
        # without changing where the tokens fall.
        for command, expected in (
            ("git diff ';' >out", [["git", "diff", ";", ">", "out"]]),
            ("git diff; >out", [["git", "diff"], [">", "out"]]),
            ("echo 'a|b' | cat", [["echo", "a|b"], ["cat"]]),
            ("x=$(git log -1) ; git diff", [["git", "log", "-1"], ["x=$"], ["git", "diff"]]),
            (">$(printf out) git diff HEAD", [["printf", "out"], [">", "$", "git", "diff", "HEAD"]]),
            ('echo "$(date)"', [["echo", "$(date)"]]),
        ):
            with self.subTest(command=command):
                tokens = gate.tokenize(command)
                masked = gate.tokenize(gate.mask_quotes(command))
                self.assertEqual(len(tokens), len(masked))
                found = gate.segments(tokens, masked)
                self.assertEqual([words for words, _ in found], expected)
                for words, twins in found:
                    self.assertEqual(len(words), len(twins))
        self.assertEqual(gate.mask_quotes(r"""a 'b c' \; "d\"e" f"""), "a QQQQQ QQ QQQQQQ f")

    # Every shape a word's quoting can take that this repository's review
    # has actually found a skew in: a bare quote, a real escape (the quote
    # mark, a backslash), a backslash in front of something shlex does not
    # treat as an escape target at all (an ordinary letter, `$`, a
    # backtick), an ANSI-C quote, an unquoted-then-quoted word, and an
    # empty pair both alone and embedded. mask_quotes_stripped()'s whole
    # point is lining its own tokens up with tokenize(command)'s, character
    # for character, so runtime_assignment() and opaque_assignment_prefix()
    # walk the two at the same index; a length that drifts is the failure
    # mode both bugs shared.
    QUOTING_ALIGNMENT_CORPUS = (
        "'x'",
        '"x"',
        r"a\zb",
        r'"a\zb"',
        r'"a\\b"',
        r'"a\"b"',
        r'"a\$b"',
        r'"a\`b"',
        "$'x'",
        "a'b c'd",
        "'GIT_EXTERNAL_DIFF'$'=./evil'",
        "'GIT_EXTERNAL_DIFF'''$'=./evil'",
    )

    # Tokens whose *real* length is deliberately shorter than their masked
    # one: an empty quoted pair that is the whole word (`''`, `""`)
    # contributes nothing to the real token but one placeholder `Q` to the
    # masked one, so tokenize() does not lose the word entirely. Nothing
    # walks past index 0 of an empty token, so the skew is harmless there
    # and excluded from the equal-length assertion by name rather than by
    # writing a second, weaker test.
    QUOTING_ALIGNMENT_EMPTY_WHOLE_WORD = ("''", '""')

    def test_the_masked_copy_used_for_index_alignment_matches_token_length(self) -> None:
        for command in self.QUOTING_ALIGNMENT_CORPUS + self.QUOTING_ALIGNMENT_EMPTY_WHOLE_WORD:
            with self.subTest(command=command):
                tokens = gate.tokenize(command)
                masked = gate.tokenize(gate.mask_quotes_stripped(command))
                self.assertEqual(
                    len(tokens),
                    len(masked),
                    f"{command!r} split into a different number of tokens once masked",
                )
                for token, twin in zip(tokens, masked, strict=True):
                    if command in self.QUOTING_ALIGNMENT_EMPTY_WHOLE_WORD:
                        continue
                    self.assertEqual(
                        len(token),
                        len(twin),
                        f"{command!r}: token {token!r} and its masked twin {twin!r} "
                        "have different lengths, so an index-based scan over them "
                        "(runtime_assignment(), opaque_assignment_prefix()) drifts",
                    )

    def test_each_word_as_typed_lexes_back_to_its_token(self) -> None:
        # raw_words() is read beside tokenize()'s words by position, so it has
        # to split where tokenize() does, and each typed word has to be the
        # text that lexes to its token -- quote marks and backslashes kept,
        # nothing from a neighbouring word -- or the wrapper check reads one
        # word's spelling for another's.
        for command in (
            *self.QUOTING_ALIGNMENT_CORPUS,
            *self.QUOTING_ALIGNMENT_EMPTY_WHOLE_WORD,
            r"""a 'b c' \; "d\"e" f""",
            r"/usr/bin\timeout 5 podman ps >out",
            r"'./shim\nohup' git diff HEAD",
            "x=$(git diff);(echo ';'|cat) <<<''",
        ):
            with self.subTest(command=command):
                tokens = gate.tokenize(command)
                raws = gate.raw_words(command)
                self.assertEqual(len(raws), len(tokens), raws)
                for token, raw in zip(tokens, raws, strict=True):
                    self.assertEqual(gate.tokenize(raw), [token], f"{raw!r} is not the word typed for {token!r}")
        self.assertEqual(gate.raw_words(r"/usr/bin\timeout 5"), [r"/usr/bin\timeout", "5"])

    def test_a_paren_glued_to_a_separator_is_read_as_both(self) -> None:
        # shlex glues adjacent punctuation into one token, so `echo x;(git
        # diff)` arrived with `;(` as a word: not a separator, not a `(`, and
        # the git after it was a word of echo's command that nothing checked.
        # `);` ran the outer command into the inner one the same way. Each
        # paren is a token of its own to bash, and `<(`/`>(` stay whole.
        for run, pieces in (
            (";(", [";", "("]),
            ("&&(", ["&&", "("]),
            ("|(", ["|", "("]),
            (");", [")", ";"]),
            (")&&(", [")", "&&", "("]),
            (")>", [")", ">"]),
            ("((", ["(", "("]),
            ("))", [")", ")"]),
            (";<(", [";", "<("]),
            (">(", [">("]),
            ("<(", ["<("]),
            (";;", [";;"]),
            (">&", [">&"]),
        ):
            with self.subTest(run=run):
                self.assertEqual(gate.punctuation_pieces(run), pieces)
        self.assertEqual(
            gate.tokenize("echo x;(git diff);<(true)"),
            ["echo", "x", ";", "(", "git", "diff", ")", ";", "<(", "true", ")"],
        )
        for command, expected in (
            ("echo x;(git diff HEAD)", [["echo", "x"], ["git", "diff", "HEAD"]]),
            ("x=$(git log -1);echo", [["git", "log", "-1"], ["x=$"], ["echo"]]),
            (
                "for f in $(git diff --name-only); do echo $f; done",
                [["git", "diff", "--name-only"], ["for", "f", "in", "$"], ["do", "echo", "$f"], ["done"]],
            ),
        ):
            with self.subTest(command=command):
                tokens = gate.tokenize(command)
                masked = gate.tokenize(gate.mask_quotes(command))
                self.assertEqual([words for words, _ in gate.segments(tokens, masked)], expected)
        self.assertIsNotNone(gate.refusal("echo x;(git diff --no-index /dev/null ./cosign.key)"))
        self.assertIsNotNone(gate.refusal("true&&(git diff --no-index /dev/null ./cosign.key)"))

    def test_a_revision_range_is_not_a_parent_directory(self) -> None:
        # `..` is a path component in one and a range operator in the other.
        # Conflating them would refuse the commonest git log argument there is.
        self.assertFalse(gate.unsafe_operand("HEAD..main"))
        self.assertFalse(gate.unsafe_operand("v1.0...v2.0"))
        self.assertTrue(gate.unsafe_operand("../sibling/file"))
        self.assertTrue(gate.unsafe_operand("docs/../../etc/passwd"))

    def test_a_leading_tilde_is_outside_the_checkout(self) -> None:
        # bash expands an unquoted leading `~` to a home directory before git
        # runs, so as an operand it names a file outside the checkout without
        # a `/` or a `..` in the spelling. A tilde anywhere else in the word
        # is a character in a revision or a filename. shlex removes quotes,
        # so `'~/x'` reaches the hook as `~/x` and is refused too, which is
        # the over-refusing direction.
        for token in ("~", "~/", "~/.aws/credentials", "~root/.bashrc", "~/.bashrc"):
            with self.subTest(token=token):
                self.assertTrue(gate.unsafe_operand(token))
        for token in ("HEAD~1", "HEAD~2..HEAD~1", "lit~eral", "x~", "HEAD:~/x"):
            with self.subTest(token=token):
                self.assertFalse(gate.unsafe_operand(token))

    def test_an_abbreviated_option_is_refused_like_its_full_spelling(self) -> None:
        # git resolves any unambiguous prefix, so matching only the full
        # spelling would leave the shortest working abbreviation permitted.
        for token in ("--no-index", "--no-ind", "--output", "--outp", "--ext-diff", "--ext"):
            with self.subTest(token=token):
                self.assertTrue(gate.refused_long(token))

    def test_an_option_that_merely_starts_the_same_is_not_refused(self) -> None:
        for token in ("--output-indicator-new=x", "--no-indent-heuristic", "--", "--stat"):
            with self.subTest(token=token):
                self.assertFalse(gate.refused_long(token))

    def test_a_clustered_short_option_is_refused_like_its_bare_spelling(self) -> None:
        # git bundles single-letter options into one word, so `-O` can sit
        # behind any boolean letter and still name an order file.
        for token in ("-O", "-Oorder1", "-aO", "-aOorder1", "-pRO/tmp/order"):
            with self.subTest(token=token):
                self.assertTrue(gate.refused_short(token))

    def test_a_value_that_contains_the_letter_is_not_an_option(self) -> None:
        # The first value-taking letter ends the options; what follows it is
        # that option's value, so the `O` in `-SOAuth` is text to search for.
        for token in ("-SOAuth", "-GOpen", "-L:Open:file", "-U0", "-20", "--output", "-", "a"):
            with self.subTest(token=token):
                self.assertFalse(gate.refused_short(token))

    def test_every_valued_short_option_is_one_git_reads_a_value_for(self) -> None:
        # VALUED_SHORT is the one place a wrong entry opens a gap: a boolean
        # letter listed there would stop the walk before an `O` behind it.
        # Each entry is checked against git's own parsing of `-<letter>Omissing`
        # with no such file present. A boolean letter leaves `-Omissing` to be
        # read next and git fails to open the order file, whatever else the
        # command does; a value-taking one swallows `Omissing` as its value and
        # never looks for the file. The order-file complaint is the signal, not
        # the output or the exit code: a boolean like `-s` also fails for
        # clashing with an output format, and an empty stdout would pass it.
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            subprocess.run(["git", "init", "-q", str(repo)], check=True)
            (repo / "a.txt").write_text("a\n")
            subprocess.run(["git", "-C", str(repo), "add", "a.txt"], check=True)

            def probe(letter: str) -> str:
                return subprocess.run(
                    ["git", "-C", str(repo), "diff", "--cached", f"-{letter}Omissing"],
                    capture_output=True,
                    text=True,
                ).stderr

            # `-a` is a boolean, so this is what the signal looks like when it
            # fires. If git rewords the message, this fails rather than every
            # check below passing for the wrong reason.
            self.assertIn("orderfile", probe("a"))
            for letter in sorted(gate.VALUED_SHORT - {"O"}):
                with self.subTest(letter=letter):
                    self.assertNotIn(
                        "orderfile",
                        probe(letter),
                        f"git looked for an order file after -{letter}, so -{letter} does "
                        "not take a value and must leave VALUED_SHORT",
                    )

    def test_a_brace_word_is_refused_because_bash_expands_it_first(self) -> None:
        # shlex does no brace expansion, so the gate reads `--outpu{t,t}=x` as
        # one word while bash hands git `--output=x --output=x`. Any refused
        # spelling can be reassembled this way, so a brace bash would expand
        # in a git word is refused rather than expanded.
        for token in ("--outpu{t,t}=x", "-aO{,}order", "{/etc/passwd,x}", "--no-inde{x,x}"):
            with self.subTest(token=token):
                self.assertTrue(gate.brace_would_expand(token))
        for token in ("--output=x", "HEAD..main", "-aOorder", "docs/quality.md"):
            with self.subTest(token=token):
                self.assertFalse(gate.brace_would_expand(token))

    def test_a_brace_bash_would_not_expand_is_left_alone(self) -> None:
        # Bash expands a brace only when a comma or a `..` range sits inside
        # it; any other brace is a literal, and git's own `@{...}` revision
        # syntax is spelled with exactly that. `git diff HEAD@{1}` is the
        # ordinary diff against the previous commit and reaches none of the
        # arguments this hook refuses, so a gate that refused it was a false
        # positive with a real cost. The last case pins that a `{` which
        # never closes is a literal too.
        for command in (
            "git diff HEAD@{1}",
            "git diff HEAD@{1} -- docs/quality.md",
            "git log main@{upstream} -1",
            "git rev-parse @{-1}",
            "git log @{2.days.ago} -1",
            "git log HEAD@{1 -1",
        ):
            with self.subTest(command=command):
                self.assertIsNone(
                    gate.refusal(command),
                    f"{command!r} is refused, and bash never expands its brace",
                )

    def test_the_brace_test_is_what_bash_would_expand_not_the_spelling(self) -> None:
        # The line is drawn where bash draws it, and errs toward refusing.
        # `@{1,2}` reads as revision syntax and is two words to bash; `{x..x}`
        # is a one-element sequence that rebuilds the flag; a comma nested one
        # level down still expands (`{{a,b}}` is `{a} {b}`); and `${VAR}` is a
        # runtime-built argument it cannot inspect, refused as before. Then
        # the mismatched form: bash pairs a `{` with the last `}` it can, so
        # `{--src-prefix=x},--no-index}` expands to `--src-prefix=x}` and
        # `--no-index`, and a depth counter that closed the brace at the
        # first `}` never saw the comma. A quoted comma or a quoted operator
        # inside the brace is still part of the word bash expands. Last, a
        # `..` between two reflog entries has the refused shape and is refused
        # although bash would leave it alone; the message names the spelling
        # to use.
        for command in (
            "git diff HEAD@{1,2}",
            "git diff --no-inde{x..x} /dev/null ./LICENSE",
            "git diff {{/dev/null,./cosign.key}}",
            "git diff ${SECRET} HEAD",
            "git diff {--src-prefix=x},--no-index} .env cosign.key",
            "git log {--format=%h},--output=.claude/settings.json} -1",
            'git diff {README.md",",cosign.key}',
            "git diff {/tmp/reference';',./cosign.key}",
            "git log HEAD@{2}..HEAD@{1}",
        ):
            with self.subTest(command=command):
                reason = gate.refusal(command)
                self.assertIsNotNone(reason, f"{command!r} is let through")
                self.assertIn("brace", reason)
        self.assertIn("HEAD~2..HEAD~1", gate.refusal("git log HEAD@{2}..HEAD@{1}") or "")

    # Git's revision syntax. Bash leaves each of these alone and the hook
    # must too; `HEAD@{1` pins that an unclosed brace is a literal as well.
    LITERAL_BRACE_WORDS = (
        "HEAD@{1}",
        "main@{upstream}",
        "@{-1}",
        "@{2.days.ago}",
        "HEAD@{1",
    )

    # The brace rule's corpus: the literal set, the ordinary expansions, the
    # two bypasses found in review of the sibling ports (mismatched braces, a
    # quoted operator inside the brace), quoted and escaped commas, nesting,
    # ranges, `${VAR}`, mismatched forms in both directions, braces after
    # --output, and quoted jq/awk programs that bash leaves alone. Each word
    # is inserted verbatim into a bash script, so the quoting is bash's.
    BRACE_CORPUS = LITERAL_BRACE_WORDS + (
        "HEAD@{2}..HEAD@{1}",
        "{a,b}",
        "{1..3}",
        "x{1..3}y",
        "a{,b}",
        "{{a,b}}",
        "--no-inde{x,x}",
        "--outpu{t,t}=FILE",
        "HEAD@{1,2}",
        "{--src-prefix=x},--no-index}",
        "{a},b}",
        "{/tmp/reference';',./cosign.key}",
        '{a",",b}',
        "{a\\,b,c}",
        '"{a,b}"',
        "'{a,b}'",
        "{a,b",
        "{a,b}}",
        "{{a,b}",
        "${OPERANDS}",
        "--output={a,b}",
        "--output=x{,}",
        "'{print $1}'",
        "'{a:1}'",
        "'{a: .x, b: .y}'",
    )

    @staticmethod
    def bash_expands(word: str) -> bool:
        """Whether bash turns `word` into more than one word.

        The word is inserted verbatim into the script text on purpose: the
        corpus is this file's, and the point is to hand bash the spelling an
        agent would type. `OPERANDS` is set so that `${OPERANDS}` splits into
        two words the way a runtime-built argument would.
        """
        result = subprocess.run(
            ["bash", "--norc", "--noprofile", "-c", 'printf "%s\\0" ' + word],
            capture_output=True,
            env={"PATH": os.environ.get("PATH", ""), "OPERANDS": "/dev/null ./cosign.key"},
            check=False,
        )
        if result.returncode != 0:
            raise AssertionError(f"bash could not run {word!r}: {result.stderr!r}")
        return result.stdout.count(b"\0") > 1

    def test_the_brace_rule_against_bash_rather_than_a_label(self) -> None:
        # Bash is the ground truth. Every corpus word bash expands must be
        # refused, and every word of the literal set must be allowed. A word
        # in neither class is only held to the first rule, so an over-refusal
        # there is not a failure. The counts keep the check from going
        # vacuous if the corpus shrinks or bash reads it differently.
        self.assertGreaterEqual(len(self.BRACE_CORPUS), 25)
        self.assertEqual(len(set(self.BRACE_CORPUS)), len(self.BRACE_CORPUS))
        expanding = 0
        for word in self.BRACE_CORPUS:
            with self.subTest(word=word):
                if not self.bash_expands(word):
                    continue
                expanding += 1
                reason = gate.refusal(f"git diff {word}")
                self.assertIsNotNone(reason, f"bash expands {word!r}; the hook let it through")
                self.assertIn("brace", reason or "")
        self.assertGreaterEqual(expanding, 15)
        for word in self.LITERAL_BRACE_WORDS:
            with self.subTest(word=word):
                self.assertFalse(self.bash_expands(word), f"bash expands {word!r}")
                self.assertIsNone(gate.refusal(f"git log {word} -1"))

    def test_a_word_bash_rebuilds_is_refused_in_a_git_invocation(self) -> None:
        # The gate reads words as typed; bash would rebuild these before git
        # runs, and the rebuilt word can spell any refused argument. `$G` is
        # a variable, `$(...)` and backticks are substitutions, `$'\\x74'` is
        # the letter t through an ANSI-C escape, and double quotes quote
        # none of them. The refusal names the word and the `$(...)` form.
        for command in (
            "git diff $(echo /dev/null) ./cosign.key",
            "git diff `echo /dev/null` ./cosign.key",
            "git diff `printf -- --no-index` ./LICENSE ./cosign.key",
            "git log --outpu$'\\x74'=cosign.pub -1",
            "G=/dev/null; git diff $G ./cosign.key",
            'git diff "$G" ./cosign.key',
            'git diff "$(echo /dev/null)" ./cosign.key',
            'git diff "`echo /dev/null`" ./cosign.key',
            "git status && git diff $G ./cosign.key",
            "git log -1 $G",
        ):
            with self.subTest(command=command):
                reason = gate.refusal(command)
                self.assertIsNotNone(reason, f"{command!r} is let through")
                self.assertIn("reads words as typed", reason or "")

    def test_a_quoted_or_escaped_dollar_is_a_literal(self) -> None:
        # Single quotes and a backslash quote `$` and the backtick, and
        # double quotes quote an escaped one. shlex hands back the same word
        # for `'$x'` and `$x`, so the rule reads the masked twin, where only
        # the `$` bash would act on survives.
        for command in (
            "git log --format='%h $x'",
            'git log --format="%h \\$x"',
            "git diff HEAD -- \\$x",
            "git log -G'\\$x' --oneline",
            "git log -S'`' -p",
            'git diff -- "a`b"'.replace("`", "\\`"),
        ):
            with self.subTest(command=command):
                self.assertIsNone(gate.refusal(command), f"{command!r} is refused")
        for twin, expands in (
            ("$G", True),
            ("$", True),
            ("Q$QQ", True),
            ("`echo", True),
            ("/dev/null`", True),
            ("QQQQQQQ", False),
            ("HEAD@{1}", False),
            ("--format=QQQQQQQ", False),
        ):
            with self.subTest(twin=twin):
                self.assertEqual(gate.expands_at_runtime(twin), expands)
        self.assertEqual(gate.mask_quotes('"a $b `c` \\$d"'), 'QQQ$QQ`Q`QQQQQ')
        self.assertEqual(gate.mask_quotes("'a $b'"), "QQQQQQ")
        self.assertEqual(gate.mask_quotes("$'\\x74'"), "$QQQQQQ")

    def test_a_dollar_on_another_command_is_not_gated(self) -> None:
        # The rule is scoped to the git invocation: a variable in the echo
        # before it, or a substitution whose *inner* command is git, is
        # bash's business, and the inner git is checked as its own segment.
        for command in (
            "echo $HOME; git diff HEAD",
            'echo "$(date)"; git diff HEAD',
            "x=$(git log -1); git diff HEAD",
            "for f in $(git diff --name-only HEAD); do echo $f; done",
            "git diff HEAD | grep $x",
        ):
            with self.subTest(command=command):
                self.assertIsNone(gate.refusal(command), f"{command!r} is refused")
        self.assertIsNotNone(gate.refusal("x=$(git diff $G ./cosign.key)"))

    # Words bash rebuilds before git runs, in every spelling the rule is
    # for, beside the quoted forms it must leave alone. Each is inserted
    # verbatim into a bash script, so the quoting is bash's; `G` is set so
    # `$G` and its relatives become a word other than the one typed.
    EXPANSION_CORPUS = (
        "$G",
        "${G}",
        "${G:-x}",
        "$(echo /dev/null)",
        "`echo /dev/null`",
        "--outpu$'\\x74'=cosign.pub",
        "--no-inde$G",
        '"$G"',
        '"$(echo /dev/null)"',
        '"`echo /dev/null`"',
        "x$G",
        "$Gx",
        "${G}x",
        "$(printf -- --no-index)",
        "'$G'",
        "'$(echo /dev/null)'",
        "'`echo /dev/null`'",
        "\\$G",
        '"\\$G"',
        "'%h $x'",
        "HEAD@{1}",
        "docs/quality.md",
    )

    # The words of that corpus bash leaves as typed, which the hook must too.
    LITERAL_EXPANSION_WORDS = (
        "'$G'",
        "'$(echo /dev/null)'",
        "'`echo /dev/null`'",
        "\\$G",
        '"\\$G"',
        "'%h $x'",
        "HEAD@{1}",
        "docs/quality.md",
    )

    @staticmethod
    def bash_rebuilds(word: str) -> bool:
        """Whether bash builds this word at runtime rather than reading it as typed.

        Two things bash exposes are read: a word built from a variable comes
        out different when the variable changes, and a command substitution
        shows in the `-x` trace as a second command run before printf. Quote
        removal alone (`'$G'`, `"\\$G"`) does neither. `G` and `Gx` are the
        variable names the corpus uses; both are set so `$Gx` reads a value
        rather than nothing. An ANSI-C escape (`$'\\x74'`) is neither a
        variable nor a command, so this reference does not see it; that
        spelling is held to REFUSED_COMMANDS and to the reach test that
        runs it through bash instead.
        """
        outputs: list[bytes] = []
        for value in ("t", "u"):
            result = subprocess.run(
                ["bash", "--norc", "--noprofile", "-x", "-c", 'printf "%s\\0" ' + word],
                capture_output=True,
                env={"PATH": os.environ.get("PATH", ""), "G": value, "Gx": value},
                check=False,
            )
            if result.returncode != 0:
                raise AssertionError(f"bash could not run {word!r}: {result.stderr!r}")
            if sum(line.startswith(b"+") for line in result.stderr.splitlines()) > 1:
                return True
            outputs.append(result.stdout)
        return outputs[0] != outputs[1]

    def test_the_expansion_rule_against_bash_rather_than_a_label(self) -> None:
        # Bash is the ground truth. Every corpus word bash rebuilds must be
        # refused, and every word of the literal set must be allowed. The
        # counts keep the check from going vacuous if the corpus shrinks.
        self.assertGreaterEqual(len(self.EXPANSION_CORPUS), 22)
        self.assertEqual(len(set(self.EXPANSION_CORPUS)), len(self.EXPANSION_CORPUS))
        rebuilt = 0
        for word in self.EXPANSION_CORPUS:
            with self.subTest(word=word):
                if not self.bash_rebuilds(word):
                    continue
                rebuilt += 1
                reason = gate.refusal(f"git diff {word}")
                self.assertIsNotNone(reason, f"bash rebuilds {word!r}; the hook let it through")
                # `${G}` meets the brace rule first; both refusals say so.
                self.assertIn("as typed", reason or "")
        self.assertGreaterEqual(rebuilt, 12)
        for word in self.LITERAL_EXPANSION_WORDS:
            with self.subTest(word=word):
                self.assertIn(word, self.EXPANSION_CORPUS)
                self.assertFalse(self.bash_rebuilds(word), f"bash rebuilds {word!r}")
                self.assertIsNone(gate.refusal(f"git log {word} -1"))

    def test_a_process_substitution_in_a_git_word_is_refused(self) -> None:
        # bash hands git a `/dev/fd/N` path for `<(...)` and `>(...)`, which
        # is outside the checkout however the word is spelled, and shlex
        # breaks the word at the `(` so `<(` arrives as a token of its own
        # with the `)` read as the end of the command. Both openings are
        # refused wherever they sit in a git invocation, and the refusal
        # names the substitution rather than the argument after it.
        for command in (
            "git diff <(true) ./cosign.key",
            "git diff <(true) /etc/passwd",
            "git diff -- <(true)",
            "git diff HEAD >(cat) -- README.md",
            "git log -p <(true)",
            "git status && git diff <(true) ./cosign.key",
        ):
            with self.subTest(command=command):
                reason = gate.refusal(command)
                self.assertIsNotNone(reason, f"{command!r} is let through")
                self.assertIn("process substitution", reason or "")

    def test_a_process_substitution_outside_a_git_invocation_is_not_gated(self) -> None:
        # The gate is about git's arguments; a diff of two other programs'
        # output is not one, and the allow list never matches it anyway.
        for command in ("diff <(ls a) <(ls b)", "cat <(echo x)"):
            with self.subTest(command=command):
                self.assertIsNone(gate.refusal(command))

    def test_a_brace_outside_a_git_invocation_is_not_gated(self) -> None:
        # The gate is about git's arguments; a jq or awk program is not one.
        for command in ("jq '{a: .x, b: .y}' x.json", "awk '{print $1}' README.md"):
            with self.subTest(command=command):
                self.assertIsNone(gate.refusal(command))

    def test_a_git_glob_is_refused_off_the_masked_twin(self) -> None:
        # The rule is what bash would expand, not the character: shlex hands
        # back the same `*.py` for `'*.py'`, `"*.py"` and `\*.py`, and only
        # the bare spelling is rewritten before git runs. A quoted pattern
        # is git's own pathspec globbing and stays an ordinary command.
        for command in (
            "git diff HEAD --outp*",
            "git diff .env*",
            "git log -1 -- tests/?",
            "git diff HEAD -- a[b]",
            "git diff HEAD -- 'quoted'*",
            "nice git diff -- *",
        ):
            with self.subTest(command=command):
                reason = gate.refusal(command) or ""
                self.assertIn("bash expands into file names", reason)
        for command in (
            "git diff -- 'tests/*.py'",
            'git diff -- "tests/*.py"',
            "git diff -- tests/\\*.py",
            "git log -1 -- 'tests/?'",
            "git diff HEAD -- 'a[b]'",
            "ls *.sh; git diff HEAD",
            "git diff HEAD | grep '^+*'",
        ):
            with self.subTest(command=command):
                self.assertIsNone(gate.refusal(command))

    def test_a_mid_word_comment_char_does_not_hide_later_operands(self) -> None:
        # bash starts a comment only at a `#` that begins a word; shlex's
        # default comment character drops everything after any `#`. If the gate
        # kept that default it would read `git diff HEAD^` and never see the
        # `/etc/passwd` operand bash passes to git.
        tokens = gate.tokenize("git diff HEAD^#x /etc/passwd")
        self.assertIn("/etc/passwd", tokens)
        self.assertIsNotNone(gate.refusal("git diff HEAD^#x /etc/passwd"))

    def test_a_global_option_is_read_only_before_the_subcommand(self) -> None:
        # `git -c x=y diff` injects configuration; `git log -c` is a diff
        # format. Position is the only thing that separates them.
        self.assertEqual(gate.global_refusal(["-c", "diff.external=x", "diff"]), "-c")
        self.assertIsNone(gate.global_refusal(["log", "-c", "-p"]))
        self.assertIsNone(gate.global_refusal(["diff", "-C"]))

    def test_a_global_option_value_given_as_the_next_word_is_stepped_over(self) -> None:
        # `--attr-source HEAD` takes HEAD as its value; reading HEAD as the
        # subcommand stopped the walk before the --git-dir after it (#889).
        self.assertEqual(
            gate.global_refusal(["--attr-source", "HEAD", "--git-dir=evil", "log"]),
            "--git-dir=evil",
        )
        self.assertIsNone(gate.global_refusal(["--attr-source", "HEAD", "log", "-c"]))
        self.assertEqual(gate.git_subcommand(["--attr-source", "HEAD", "difftool"]), "difftool")
        self.assertEqual(gate.git_subcommand(["--attr-source=HEAD", "log"]), "log")
        self.assertEqual(gate.git_subcommand(["--attr-source", "HEAD"]), "")
        self.assertEqual(gate.git_subcommand(["--shallow-file", "HEAD", "log"]), "log")

    def test_git_reads_the_shallow_file_option_the_way_the_gate_does(self) -> None:
        # --shallow-file takes its value as the next word and quotes the
        # first line it cannot parse, which is why it is refused before a
        # subcommand and why the walk steps over its value.
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            subprocess.run(["git", "init", "-q", str(repo)], check=True)
            subprocess.run(
                ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@x",
                 "commit", "-q", "--allow-empty", "-m", "x"],
                check=True,
            )
            (repo / "probe").write_text("PROBE_LINE=hit\n")
            result = subprocess.run(
                ["git", "-C", str(repo), "--shallow-file", "probe", "log", "-1"],
                capture_output=True, text=True, check=False,
            )
            self.assertIn("PROBE_LINE=hit", result.stderr)
            self.assertEqual(gate.global_refusal(["--shallow-file", "probe", "log"]), "--shallow-file")

    def test_env_reads_a_split_string_value_ahead_of_its_later_words(self) -> None:
        # The corpus rows for env -S (#891) are also refused by other rules,
        # so they pass even when env_empties_or_unsets() misreads the split
        # value. These read it directly: the value is env's next arguments,
        # the words after it follow, and the option is named as typed.
        read = gate.env_empties_or_unsets
        self.assertEqual(read(["--split-string=-i"]), "--split-string=-i")
        self.assertEqual(read(["--split-string", "-i"]), "--split-string -i")
        # The value is everything after the first "=", later ones included.
        self.assertEqual(read(["--split-string=-i FOO=x"]), "--split-string=-i FOO=x")
        # The words after the value are read once, starting right after it.
        self.assertEqual(read(["--split-string=-v", "-i", "-v"]), "--split-string=-v")
        self.assertEqual(read(["--split-string", "-u", "GIT_CONFIG_COUNT"]), "--split-string -u")
        self.assertIsNone(read(["--split-string", "-u", "FOO"]))
        # A trailing --split-string has no value to read.
        self.assertIsNone(read(["--split-string"]))
        # Only --chdir takes the next word; any other long option does not.
        self.assertEqual(read(["--debug", "-i"]), "-i")
        self.assertIsNone(read(["--chdir", "-i"]))

    def test_env_steps_over_an_argv0_name_and_nothing_else(self) -> None:
        # The corpus rows for env -a / --argv0 (#900) name one ordinary
        # NAME followed by -i or -u, so they pass when the step-over is
        # read from the wrong word or reaches past the end of the words.
        # These read env_empties_or_unsets() directly.
        read = gate.env_empties_or_unsets
        # A trailing -a or --argv0 has no name to read. Reaching past the
        # end raises, and a hook that raises lets the whole command run.
        self.assertIsNone(read(["-a"]))
        self.assertIsNone(read(["--argv0"]))
        self.assertIsNone(read(["-va"]))
        # The name is the word right after the option, not the one after it.
        self.assertEqual(read(["-a", "name", "-i"]), "-i")
        self.assertEqual(read(["--argv0", "name", "-i"]), "-i")
        # A word after -a that looks like an option is read as one.
        self.assertEqual(read(["-a", "-i", "git"]), "-i")
        self.assertEqual(read(["--argv0", "-i", "git"]), "-i")
        # Only -a ending its cluster and a detached --argv0 take the next
        # word: another short or long option leaves it as env's command.
        self.assertIsNone(read(["-v", "name", "-i"]))
        self.assertIsNone(read(["-av", "name", "-i"]))
        self.assertIsNone(read(["--debug", "name", "-i"]))
        self.assertIsNone(read(["--argv0=name", "git", "-i"]))

    def test_operand_assigning_builtins_read_exactly_their_name_word(self) -> None:
        # The corpus rows for read, printf -v, getopts and readarray (#905)
        # are refused by more than one pass, so they still pass when
        # builtin_assigned_environment() reads the wrong word or reaches
        # past the last one. These read it directly.
        def name(words: list[str]) -> str | None:
            found = gate.builtin_assigned_environment(words)
            return None if found is None else found[1]

        # printf takes its name from the -v word or the word right after
        # it, with nothing further needed.
        self.assertEqual(name(["printf", "-vPATH", "%s", "x"]), "PATH")
        self.assertEqual(name(["printf", "-v", "HOME", "%s", "x"]), "HOME")
        self.assertEqual(name(["printf", "-v", "HOME"]), "HOME")
        # A trailing -v or getopts with one operand has no name to read.
        # Reaching past the end raises, and a hook that raises lets the
        # whole command run.
        self.assertIsNone(name(["printf", "-v"]))
        self.assertIsNone(name(["getopts", "x"]))
        self.assertEqual(name(["getopts", "x", "HOME"]), "HOME")
        # printf without -v assigns nothing, and -v means nothing to
        # another program.
        self.assertIsNone(name(["printf"]))
        self.assertIsNone(name(["printf", "%s", "HOME"]))
        self.assertIsNone(name(["echo", "-vHOME"]))
        # A subscript assigns the variable itself.
        self.assertEqual(name(["readarray", "PATH[0]"]), "PATH")

    def test_arithmetic_is_read_to_the_parens_that_close_it(self) -> None:
        def name(text: str) -> str | None:
            tokens = text.split()
            found = gate.arithmetic_named_environment(tokens, tokens)
            return None if found is None else found[0]

        self.assertEqual(name("( ( PATH = 1 ) )"), "PATH")
        # A nested group does not close the expression, at any depth.
        self.assertEqual(name("( ( ( 1 ) + PATH ) )"), "PATH")
        self.assertEqual(name("( ( ( ( 1 ) ) + PATH ) )"), "PATH")
        self.assertEqual(name("( ( 1 ) + PATH )"), "PATH")
        # Words after the closing parens are not arithmetic.
        self.assertIsNone(name("( ( 1 ) ) PATH"))
        self.assertIsNone(name("( ( ( 1 ) ) ) PATH"))
        # A second expression straight after the first is read too.
        self.assertEqual(name("( ( 1 ) ) ( ( PATH ) )"), "PATH")
        # One paren is a subshell, whatever opens later.
        self.assertIsNone(name("( PATH )"))
        self.assertIsNone(name("( x ( PATH ) )"))
        # Running out of tokens must not raise: a hook that raises lets the
        # whole command run.
        self.assertIsNone(name("("))
        self.assertIsNone(name("( ( 1"))

    def test_a_number_comparison_in_double_brackets_is_read_as_arithmetic(self) -> None:
        # #979: `[[ x=HOME=1 -eq 1 ]]` assigns HOME.
        def name(text: str) -> str | None:
            tokens = text.split()
            found = gate.arithmetic_named_environment(tokens, tokens)
            return None if found is None else found[0]

        for operator in ("-eq", "-ne", "-lt", "-le", "-gt", "-ge"):
            with self.subTest(operator=operator):
                self.assertEqual(name(f"[[ x=HOME=1 {operator} 1 ]]"), "HOME")
                self.assertEqual(name(f"[[ 1 {operator} x=HOME=1 ]]"), "HOME")
        # A string test is not arithmetic, and words after the close are
        # not inside it.
        self.assertIsNone(name("[[ HOME == x ]]"))
        self.assertIsNone(name("[[ -n HOME ]]"))
        self.assertIsNone(name("[[ 1 -eq 1 ]] HOME"))
        self.assertIsNone(name("[[ 1 -eq 1 ]] && [[ HOME == x ]]"))
        # The close is found at any distance from the open.
        self.assertIsNone(name("[[ ! 1 -eq 1 ]] HOME"))
        # A name a `$` expands is read before the comparison runs.
        self.assertIsNone(name("[[ ${#PATH} -gt 0 ]]"))
        self.assertIsNone(name("[[ $HOME -eq 0 ]]"))
        # No close: read to the end, without raising.
        self.assertEqual(name("[[ 1 -eq PATH"), "PATH")
        self.assertIsNone(name("[["))

    def test_arithmetic_operands_are_the_substrings_and_subscripts(self) -> None:
        # #977: `${x:HOME=1}`, `${x:0:HOME=1}` and `a[HOME=1]=x` assign HOME.
        def operands(command: str) -> list[str]:
            return list(gate.arithmetic_operands(command))

        self.assertEqual(operands("${x:HOME=1}"), ["HOME=1"])
        self.assertEqual(operands("${x:0:HOME=1}"), ["0:HOME=1"])
        self.assertEqual(operands("a${x:1}b${y:2}c"), ["1", "2"])
        self.assertEqual(operands("${x: -1} HOME"), [" -1"])
        self.assertEqual(operands("${x:}"), [""])
        # Read to the closing brace, past what the lexer splits on.
        self.assertEqual(operands("${x: 1 && (y)\n| z; w}"), [" 1 && (y)\n| z; w"])
        # A quoted or escaped brace closes nothing.
        self.assertEqual(operands("""${x:'}'+"}"+\\}+y}"""), ["""'}'+"}"+\\}+y"""])
        # Every parameter shape, and a subscript before the colon.
        self.assertEqual(operands("${1:HOME}"), ["HOME"])
        self.assertEqual(operands("${@:HOME}"), ["HOME"])
        self.assertEqual(operands("${!x:HOME}"), ["HOME"])
        self.assertEqual(operands("${a[b[0]]:HOME}"), ["b[0]", "HOME"])
        self.assertEqual(operands("${#a[i]}"), ["i"])
        # The other `:` expansions are not substrings.
        for operator in "-=+?":
            with self.subTest(operator=operator):
                self.assertEqual(operands("${x:" + operator + "HOME}"), [])
        self.assertEqual(operands("${x}"), [])
        self.assertEqual(operands("${x/a:b/c}"), [])
        self.assertEqual(operands("${}"), [])
        # A nested expansion neither closes the outer one nor is skipped.
        self.assertEqual(operands("${x:${y:HOME}}"), ["${y:HOME}", "HOME"])
        # An unclosed one is read to the end.
        self.assertEqual(operands("${x:HOME"), ["HOME"])
        self.assertEqual(operands("${a[HOME"), ["HOME"])
        # Only a live `$` opens an expansion.
        self.assertEqual(operands("'${x:HOME}' \\${x:HOME}"), [])
        self.assertEqual(operands('"${x:HOME}"'), ["HOME"])
        # A subscript is read where it is assigned, and only unquoted.
        self.assertEqual(operands("a[i]=1; b[ j ]+=2"), ["i", " j "])
        self.assertEqual(operands("a=([k]=1 [l]=2)"), ["k", "l"])
        self.assertEqual(operands("ls a[i] x=y[0] [ -n z ]"), [])
        self.assertEqual(operands("echo 'a[i]=1'"), [])
        self.assertEqual(operands("a[i"), [])
        # #984: the legacy `$[ ... ]` expansion, read to its closing bracket.
        self.assertEqual(operands("echo $[HOME=7]"), ["HOME=7"])
        self.assertEqual(operands("$[ a[i] + 1 ]x"), [" a[i] + 1 "])
        self.assertEqual(operands('"$[HOME]"'), ["HOME"])
        self.assertEqual(operands("'$[HOME]' \\$[HOME]"), [])
        self.assertEqual(operands("$[HOME"), ["HOME"])
        # The reader keeps going past a dead or malformed opening: a quoted
        # `${`, an empty `${}` or a quoted `$[` earlier in the command does
        # not hide a live one after it.
        self.assertEqual(operands("'${x:1}' ${y:HOME}"), ["HOME"])
        self.assertEqual(operands("${} ${x:HOME}"), ["HOME"])
        self.assertEqual(operands("'$[1]' $[HOME]"), ["HOME"])
        # An escape steps over one character only, so the brace after an
        # escaped one still closes, and a quote holds every character up
        # to its own closing mark, not only the first.
        self.assertEqual(operands("${x:\\}} HOME"), ["\\}"])
        self.assertEqual(operands("${x:'a}'} HOME"), ["'a}'"])
        self.assertEqual(operands('${x:"a}"} HOME'), ['"a}"'])

    def test_a_descriptor_variable_redirection_assigns_its_name(self) -> None:
        # #990: bash assigns the new descriptor's number to the name, so the
        # premise is run rather than assumed.
        bash = shutil.which("bash")
        if bash is not None:
            result = subprocess.run(
                [bash, "-c", 'exec {HOME}>/dev/null; printf %s "$HOME"'],
                capture_output=True,
                text=True,
                check=True,
            )
            self.assertTrue(result.stdout.isdigit(), result.stdout)
        name = gate.descriptor_named_environment
        for operator in (">", ">>", "<", "<>", ">|", ">&", "<<", "<<<"):
            with self.subTest(operator=operator):
                self.assertEqual(name(f"exec {{HOME}}{operator}x")[0], "HOME")
        self.assertEqual(name(": {PATH}>/dev/null")[0], "PATH")
        self.assertEqual(name("x;{XDG_CONFIG_HOME}>f")[0], "XDG_CONFIG_HOME")
        self.assertEqual(name("(exec {GIT_DIR}<f)")[0], "GIT_DIR")
        self.assertIsNone(name("exec {fd}>/dev/null"))
        self.assertIsNone(name("echo '{HOME}'>f \\{HOME}>g"))
        self.assertIsNone(name('echo "{HOME}">f'))
        self.assertIsNone(name("echo x{HOME}>f ${HOME}>g"))
        self.assertIsNone(name("echo {HOME} >f"))
        self.assertIsNone(name("{ echo HOME; }>f"))
        self.assertEqual(name("exec {PATH[0]}>f")[0], "PATH")
        self.assertEqual(name("exec {a[HOME=7]}>f")[0], "HOME")
        self.assertEqual(name("exec {a['HOME=7']}<f")[0], "HOME")
        self.assertEqual(name("exec {a[b[0]=HOME=7]}>f")[0], "HOME")
        self.assertIsNone(name("exec {fds[$HOME]}>f"))
        self.assertIsNone(name("echo {a[HOME=7]} >f"))
        self.assertIsNone(name("echo '{a[HOME=7]}>f'"))
        self.assertIsNone(name("echo {a[HOME=7"))

    def test_a_builtin_evaluates_the_subscript_of_a_name_it_takes(self) -> None:
        def name(*words: str) -> str | None:
            found = gate.builtin_subscript_environment(list(words))
            return None if found is None else found[0]

        for builtin in ("declare", "typeset", "local", "read", "unset"):
            with self.subTest(builtin=builtin):
                self.assertEqual(name(builtin, "a[x=HOME=1]"), "HOME")
        for builtin in ("printf", "test", "["):
            with self.subTest(builtin=builtin):
                self.assertEqual(name(builtin, "-v", "a[HOME=1]"), "HOME")
                self.assertIsNone(name(builtin, "a[HOME=1]"))
        self.assertEqual(name("printf", "-va[PATH=1]", "x"), "PATH")
        self.assertIsNone(name("grep", "-v", "a[HOME]"))
        self.assertIsNone(name("read", "line"))
        self.assertIsNone(name())
        self.assertIn(
            "array subscript", gate.refusal("unset 'a[HOME=1]'; git log -p")
        )
        # The reason names the builtin, not one of its operands.
        self.assertIn(
            "`unset` is given an array subscript",
            gate.refusal("unset 'a[HOME=1]' b; git log -p"),
        )
        # Only the subscript is read, not the array's own name.
        self.assertEqual(gate.subscript_names("HOME[i]"), ["i"])
        self.assertEqual(gate.subscript_names("a[x=HOME=1]"), ["x", "HOME"])
        self.assertEqual(gate.subscript_names("HOME"), [])

    def test_let_names_a_refused_variable_in_any_operand(self) -> None:
        def name(*words: str) -> str | None:
            found = gate.let_named_environment(list(words))
            return None if found is None else found[0]

        self.assertEqual(name("let", "x=HOME=1"), "HOME")
        self.assertEqual(name("let", "n=1", "m=PATH=1"), "PATH")
        self.assertEqual(name("let", "HOME = 1"), "HOME")
        # The name is read bare, as attribute_option() and the subscript reader do.
        self.assertEqual(name("$(let", "x=HOME=1"), "HOME")
        self.assertIsNone(name("let", "n=${#HOME}"))
        self.assertIsNone(name("let", "n=1"))
        self.assertIsNone(name("echo", "x=HOME=1"))
        self.assertIsNone(name())

    def test_attribute_named_environment_reads_the_whole_command(self) -> None:
        found = gate.attribute_named_environment(
            ["declare", "-i", "n"], ["declare", "-i", "n;", "n=HOME=5"]
        )
        self.assertEqual(found[:2] if found else None, ("-i", "HOME"))
        # The third item is the reach of the name found, for the reason text.
        self.assertEqual(found, ("-i", "HOME", gate.refused_environment_name(["HOME"])[1]))
        self.assertNotEqual(found[2], "HOME")
        self.assertIsNone(
            gate.attribute_named_environment(["declare", "-i", "n=1"], ["declare", "-i", "n=1"])
        )
        self.assertIsNone(
            gate.attribute_named_environment(["declare", "-r", "v"], ["declare", "-r", "HOME"])
        )
        self.assertIsNone(gate.attribute_named_environment([], ["HOME"]))

    def test_arithmetic_names_drop_the_names_a_dollar_expands(self) -> None:
        names = gate.arithmetic_names
        self.assertEqual(names("x=HOME=1"), ["x", "HOME"])
        self.assertEqual(names("${#PATH} + $HOME + ${HOME} + ${!r}"), [])
        self.assertEqual(names("$x+HOME"), ["HOME"])
        self.assertEqual(names("}:PATH=1"), ["PATH"])

    def test_refused_environment_name_is_the_first_listed_name(self) -> None:
        found = gate.refused_environment_name(["x", "MYPATH", "GIT_CONFIG_COUNT", "HOME"])
        self.assertIsNotNone(found)
        self.assertEqual(found[0], "GIT_CONFIG_COUNT")
        self.assertIsNone(gate.refused_environment_name(["x", "MYPATH", "home"]))
        self.assertIsNone(gate.refused_environment_name([]))

    def test_builtin_words_step_over_a_wrappers_options(self) -> None:
        # #979: `command -p read HOME` reached the operand reader with `-p`
        # as its first word.
        def words(text: str) -> list[str]:
            return gate.builtin_words(gate.command_words(text.split()))

        self.assertEqual(words("command -p read HOME"), ["read", "HOME"])
        self.assertEqual(words("command -p -- printf -v HOME 1"), ["printf", "-v", "HOME", "1"])
        self.assertEqual(words("builtin read HOME"), ["read", "HOME"])
        # Without a wrapper an option word is the builtin's own.
        self.assertEqual(words("read -r HOME"), ["read", "-r", "HOME"])
        self.assertEqual(words("command -p"), [])
        found = gate.builtin_assigned_environment(words("command -p read HOME"))
        self.assertEqual(found[:2], ("read", "HOME"))

    def test_attribute_option_finds_integer_and_reference_declarations(self) -> None:
        # #977: -i makes a later assignment arithmetic, -n makes it assign
        # the variable named.
        option = gate.attribute_option
        self.assertEqual(option(["declare", "-i", "n=1"]), "-i")
        self.assertEqual(option(["local", "-n", "r=x"]), "-n")
        self.assertEqual(option(["typeset", "-gi", "n"]), "-gi")
        self.assertEqual(option(["declare", "-r", "-n", "r"]), "-n")
        self.assertEqual(option(["declare", "n=1", "-i"]), "-i")
        self.assertIsNone(option(["declare", "-a", "list"]))
        self.assertIsNone(option(["declare", "+i", "n"]))
        self.assertIsNone(option(["declare", "in=1"]))
        self.assertIsNone(option(["export", "-n", "x"]))
        self.assertIsNone(option(["readonly", "-i"]))
        self.assertIsNone(option([]))

    def test_an_attribute_declaration_refuses_a_named_variable_anywhere_in_the_command(self) -> None:
        # The declaration and the assignment it changes need not share a
        # command: `declare -i n; n=HOME=1` and a nameref used after it.
        for command in (
            "declare -i n; n=HOME=5; git log -p",
            "declare -n r\nr=HOME\nr=/tmp\ngit log -p",
            "command declare -i n=HOME=1; git log -p",
            "if declare -i n=PATH=1; then git log -1; fi",
        ):
            with self.subTest(command=command):
                reason = gate.refusal(command)
                self.assertIsNotNone(reason)
                self.assertIn("leave the attribute off", reason)
                self.assertNotIn("separate Bash call", reason)
        # The reason quotes the builtin and the option that gave the attribute.
        self.assertIn("`declare -i` gives", gate.refusal("declare -i n=HOME=1; git log -p"))
        self.assertIsNone(gate.refusal("declare -i n=1; git log -1"))
        self.assertIsNone(gate.refusal("echo declare -i n=HOME=1; git log -1"))

    def test_a_let_operand_is_read_whole(self) -> None:
        # #979: let reads each operand as an expression, so a chained
        # assignment's second name is assigned too.
        for command in (
            "let x=HOME=1; git log -p",
            "let n=1 m=HOME=1; git log -p",
            "command -p let x=PATH=1; git log -1",
            "let 'HOME = 1'; git log -p",
        ):
            with self.subTest(command=command):
                reason = gate.refusal(command)
                self.assertIsNotNone(reason)
        self.assertIn("`let` expression", gate.refusal("let x=HOME=1; git log -p"))
        self.assertIsNone(gate.refusal("let i=1 j=i+1; git log -1"))
        self.assertIsNone(gate.refusal("echo let x=HOME=1; git log -1"))

    def test_a_shellcheck_glob_is_judged_by_the_files_it_names(self) -> None:
        # The one expansion the scan performs instead of refusing, because
        # this repository's own lint command ends in a glob. So the test is
        # what bash would hand shellcheck: the same pattern is refused or
        # allowed by what is on disk beside it, not by how it is spelled.
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, "ok.sh").write_text("#!/bin/bash\ntrue\n")
            here = os.getcwd()
            os.chdir(tmp)
            try:
                self.assertIsNone(gate.refusal("shellcheck *.sh"))
                self.assertIsNone(gate.refusal("shellcheck .env*"))
                Path(tmp, ".env").write_text("TOKEN=stand-in\n")
                self.assertIsNotNone(
                    gate.refusal("shellcheck .env*"),
                    "a glob that now names a denied file is let through, and bash "
                    "expands it before shellcheck prints the file back",
                )
                Path(tmp, "tls.pem").write_text("-----BEGIN-----\n")
                self.assertIsNotNone(
                    gate.refusal("shellcheck *"),
                    "a bare glob beside a denied file is let through; bash expands it "
                    "to that file, which is not a dotfile and not hidden from it",
                )
                self.assertIsNone(
                    gate.refusal("shellcheck '.env*'"),
                    "a quoted glob is a literal to bash, and no file is named .env*",
                )
            finally:
                os.chdir(here)

    def test_a_hadolint_glob_is_judged_by_the_files_it_names(self) -> None:
        # The same expansion as the shellcheck glob above, on hadolint's
        # operand: the pattern is refused or allowed by what is on disk
        # beside it, because bash expands it before hadolint echoes the
        # start of a file it cannot parse.
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, "Containerfile").write_text("FROM scratch\n")
            here = os.getcwd()
            os.chdir(tmp)
            try:
                self.assertIsNone(gate.refusal("hadolint Container*"))
                self.assertIsNone(gate.refusal("hadolint .env*"))
                Path(tmp, ".env").write_text("TOKEN=stand-in\n")
                self.assertIsNotNone(
                    gate.refusal("hadolint .env*"),
                    "a glob that now names a denied file is let through, and bash "
                    "expands it before hadolint echoes the start of the file",
                )
                Path(tmp, "tls.pem").write_text("-----BEGIN-----\n")
                self.assertIsNotNone(
                    gate.refusal("hadolint *"),
                    "a bare glob beside a denied file is let through; bash expands it "
                    "to that file",
                )
                self.assertIsNotNone(gate.refusal("hadolint *.pem"))
                self.assertIsNone(
                    gate.refusal("hadolint '.env*'"),
                    "a quoted glob is a literal to bash, and no file is named .env*",
                )
                self.assertIsNotNone(
                    gate.refusal("hadolint /etc/*"),
                    "a glob that starts outside the checkout is refused unexpanded",
                )
            finally:
                os.chdir(here)

    def test_a_denied_shape_is_matched_on_the_basename(self) -> None:
        # `Read(**/*.pem)` denies the shape wherever it sits, and a
        # `cosign.key` one directory down is the same secret as the one at
        # the root, so the scan does not anchor on the path.
        for path in ("cosign.key", "a/b/cosign.key", ".env", "x/.env.local", "a/k.pem"):
            with self.subTest(path=path):
                self.assertTrue(gate.denied_read_shape(path))
        for path in ("contrib/aib", "tests/e2e/lib.sh", "docs/env.md", "pem.sh"):
            with self.subTest(path=path):
                self.assertFalse(gate.denied_read_shape(path))

    def test_a_refused_environment_word_is_read_as_a_word_not_a_position(self) -> None:
        # The assignment stands before the command name, so there is no
        # invocation to scope the refusal to when the word is read: the test is
        # the word itself, wherever in the command it sits. A name that merely
        # starts or ends the same is a different variable and is not refused,
        # or the rule would spread to words that set nothing. `GIT_CONFIG*` is
        # the one pattern with a wildcard, because the family is numbered.
        for word, name in (
            ("SHELLCHECK_OPTS=./.env", "SHELLCHECK_OPTS"),
            ("SHELLCHECK_OPTS=", "SHELLCHECK_OPTS"),
            ("SHELLCHECK_OPTS=-s bash", "SHELLCHECK_OPTS"),
            ("SHELLCHECK_OPTS+=./.env", "SHELLCHECK_OPTS"),
            ("SHELLCHECK_OPTS+=", "SHELLCHECK_OPTS"),
            ("-SSHELLCHECK_OPTS+=./.env shellcheck contrib/aib", "SHELLCHECK_OPTS"),
            ("-SSHELLCHECK_OPTS=./.env shellcheck contrib/aib", "SHELLCHECK_OPTS"),
            ("--split-string=SHELLCHECK_OPTS=./.env shellcheck contrib/aib", "SHELLCHECK_OPTS"),
            ("GIT_EXTERNAL_DIFF=/tmp/evil", "GIT_EXTERNAL_DIFF"),
            ("GIT_CONFIG_KEY_0=diff.external", "GIT_CONFIG_KEY_0"),
            ("GIT_CONFIG_COUNT=1", "GIT_CONFIG_COUNT"),
            ("LD_PRELOAD=x.so", "LD_PRELOAD"),
            ("PYTHONPATH+=/tmp", "PYTHONPATH"),
            ("-SGIT_DIR=/tmp/other/.git git log", "GIT_DIR"),
            ("BASH_FUNC_echo%%=() { /tmp/x; }", "BASH_FUNC_echo%%"),
        ):
            with self.subTest(word=word):
                found = gate.assigned_environment(word)
                self.assertIsNotNone(found, f"{word!r} assigns nothing")
                self.assertEqual((found or ("", ""))[0], name)
        for word in (
            "SHELLCHECK_OPTS",
            "MY_SHELLCHECK_OPTS=./.env",
            "SHELLCHECK_OPTS_EXTRA=./.env",
            "SHELLCHECKOPTS=./.env",
            "GIT_EXTERNAL_DIFF",
            "MY_GIT_DIR=/tmp",
            "PAGER=cat",
            "GIT_PAGER=cat",
            "FOO=bar",
            "shellcheck",
            "contrib/aib",
            "-x",
        ):
            with self.subTest(word=word):
                self.assertIsNone(gate.assigned_environment(word))

    def test_every_refused_variable_says_what_it_reaches(self) -> None:
        # The table is the corpus: a variable is one row, and the clause beside
        # it is what the refusal is built from. A row with no clause would
        # refuse with a sentence the model cannot act on.
        for pattern, reach in gate.REFUSED_ENVIRONMENT:
            with self.subTest(pattern=pattern):
                self.assertTrue(pattern.strip(), "a row with no name")
                self.assertGreater(len(reach), 20, f"{pattern} says nothing about its reach")
        names = [pattern for pattern, _ in gate.REFUSED_ENVIRONMENT]
        self.assertEqual(len(names), len(set(names)), "a variable is listed twice")

    def test_every_refused_variable_is_refused_in_every_spelling(self) -> None:
        # What makes dropping a row from the table fail: each name is held in
        # the three positions the corpus is about -- on the command, behind a
        # wrapper, and in a command of its own -- so a row removed here is a
        # failure rather than a silently reopened hole. A `*` in the pattern
        # stands for the rest of a numbered family.
        for pattern, _ in gate.REFUSED_ENVIRONMENT:
            name = pattern.replace("*", "_0")
            for command in (
                f"{name}=x git diff HEAD",
                f"{name}+=x shellcheck contrib/aib",
                f"env {name}=x podman images",
                f"export {name}=x; hadolint Containerfile",
                f"declare -x {name}=x",
            ):
                with self.subTest(command=command):
                    self.assertIsNotNone(
                        gate.refusal(command),
                        f"{pattern} is in REFUSED_ENVIRONMENT and {command!r} is let through",
                    )

    def test_a_trap_action_is_read_to_the_depth_eval_text_is(self) -> None:
        limit = gate.EVAL_DEPTH_LIMIT
        nested = ["trap", "trap : EXIT", "EXIT"]
        self.assertEqual([item[0] for item in gate.trapped_commands(nested)], ["trap : EXIT", ":"])
        list(gate.trapped_commands(nested, limit - 2))
        with self.assertRaises(gate.OverBudget):
            list(gate.trapped_commands(nested, limit - 1))
        list(gate.trapped_commands(["trap", "eval " * (limit - 1) + ":", "EXIT"]))
        with self.assertRaises(gate.OverBudget):
            list(gate.trapped_commands(["trap", "eval " * limit + ":", "EXIT"]))

    def test_a_word_keeps_its_quotes_unless_env_splits_it(self) -> None:
        self.assertIsNone(gate.assigned_environment("'PATH=x'"))
        found = gate.assigned_environment("'PATH=x'", split=True)
        self.assertEqual(found[0] if found else None, "PATH")

    def test_the_default_value_refusal_names_the_variable_and_the_safe_spelling(self) -> None:
        for command in (": ${HOME:=/tmp/x}", "eval ': ${HOME:=/tmp/x}'"):
            with self.subTest(command=command):
                reason = gate.refusal(command) or ""
                self.assertIn("`${HOME:=value}` or `${HOME=value}` expansion assigns HOME", reason)
                self.assertIn("`${HOME:-value}` reads the name", reason)

    def test_an_export_refusal_names_the_builtin_and_the_word(self) -> None:
        for command, named in (
            ("declare -fx echo", "`declare` exports a shell function"),
            ("export -r {BASH_ENV,X}=/tmp/x", "`export` is given {BASH_ENV,X}=/tmp/x, a brace list"),
        ):
            with self.subTest(command=command):
                self.assertIn(named, gate.refusal(command) or "")

    def test_the_shellcheck_environment_refusal_names_the_variable(self) -> None:
        # The model retries a refusal it cannot act on rather than reporting
        # it, and the generic environment refusal for a gated command names
        # only the variable it found; this one has to say what the linter does
        # with that variable, or the retry is "the same thing behind `env`".
        reason = gate.refusal("env SHELLCHECK_OPTS=./.env shellcheck contrib/aib")
        self.assertIsNotNone(reason)
        self.assertIn("SHELLCHECK_OPTS", reason or "")
        self.assertIn("prepends", reason or "")

    def test_the_operand_scan_reads_past_every_value_taking_option(self) -> None:
        # An option whose value the scan does not skip is read as a path, and
        # a path the scan does not reach is read as an option; both spellings
        # of each option are checked because shellcheck accepts both.
        for option in sorted(gate.SHELLCHECK_VALUE_OPTIONS):
            with self.subTest(option=option):
                self.assertIsNone(gate.refusal(f"shellcheck {option} x contrib/aib"))
                self.assertIsNotNone(
                    gate.refusal(f"shellcheck {option} x ./cosign.key"),
                    f"{option}'s value swallowed the operand after it",
                )


class AssignmentSubstitutionTests(unittest.TestCase):
    """A substitution in an assignment's value runs before bash stores it (#955).

    Without the quotes `x=$(git log --output=x -1)` splits the substitution
    off as a command of its own; with them the whole assignment is one word,
    and only its value, read as a command string, shows the git inside.
    """

    def test_the_value_of_a_quoted_substitution_is_read(self) -> None:
        for command, value in (
            ('x="$(git log -1)"', "$(git log -1)"),
            ('x="`git log -1`"', "`git log -1`"),
            ('x+="$(git log -1)"', "$(git log -1)"),
        ):
            with self.subTest(command=command):
                tokens = gate.tokenize(command)
                twins = gate.tokenize(gate.mask_quotes_stripped(command))
                self.assertEqual(gate.assignment_substitution(tokens[0], twins[0]), value)

    def test_a_value_bash_runs_nothing_in_is_not_read(self) -> None:
        for command in ("x='$(git log --output=x -1)'", 'x="$PWD"', "x=1"):
            with self.subTest(command=command):
                tokens = gate.tokenize(command)
                twins = gate.tokenize(gate.mask_quotes_stripped(command))
                self.assertIsNone(gate.assignment_substitution(tokens[0], twins[0]))

    def test_the_walk_keeps_every_assignment_word_and_an_array_element(self) -> None:
        self.assertEqual(
            gate.command_words(["a=1", "b+=2", "true", "c=3"]).assigned,
            [("a=1", "a=1"), ("b+=2", "b+=2")],
        )
        self.assertEqual(gate.command_words(["x[0]=1"]).assigned, [("x[0]=1", "x[0]=1")])
        self.assertEqual(gate.command_words(["git", "diff"]).assigned, [])

    def test_the_refusal_names_the_assignment_and_the_inner_reason(self) -> None:
        reason = gate.refusal('x="$(git log --output=x -1)"')
        self.assertIn("x=$(git log --output=x -1) runs `$(git log --output=x -1)`", reason)
        self.assertIn(gate.refusal("git log --output=x -1"), reason)


class NameSubstitutionTests(unittest.TestCase):
    """A quoted substitution in the name position runs before anything else (#958).

    `x=("$(git log --output=x -1)")` splits into `x=`, `(` and the
    substitution, which stands where the next command's name would, and no
    reader looked at a name word for a command it runs.
    """

    def test_the_name_word_of_a_quoted_substitution_is_read(self) -> None:
        for words, value in (
            (["$(git log -1)"], "$(git log -1)"),
            (["`git log -1`", "b"], "`git log -1`"),
        ):
            with self.subTest(words=words):
                self.assertEqual(gate.name_substitution(gate.command_words(words)), value)

    def test_a_name_bash_runs_nothing_in_is_not_read(self) -> None:
        for words in (["git", "diff"], ["echo", "$(git log -1)"], ['x[0]=$(git log -1)'], []):
            with self.subTest(words=words):
                self.assertIsNone(gate.name_substitution(gate.command_words(words)))
        command = "x=('$(git log --output=x -1)')"
        tokens = gate.tokenize(command)
        twins = gate.tokenize(gate.mask_quotes_stripped(command))
        self.assertIsNone(gate.name_substitution(gate.command_words(tokens[2:3], twins[2:3])))

    def test_the_refusal_names_the_substitution_and_the_inner_reason(self) -> None:
        reason = gate.refusal('x=("$(git log --output=x -1)")')
        self.assertIn("`$(git log --output=x -1)` runs its command first", reason)
        self.assertIn(gate.refusal("git log --output=x -1"), reason)

    def test_a_whole_backtick_command_does_not_read_itself_again(self) -> None:
        # The name word of `` `git log -1` `` is the whole command again, so
        # reading it would recurse until Python's limit, an exit the hook
        # does not block on.
        self.assertIsNotNone(gate.refusal("`git log --output=x -1`"))


class MainTests(unittest.TestCase):
    def test_a_refused_command_exits_two_and_explains(self) -> None:
        code, err = run_main(hook_input("git diff --no-index /dev/null ./cosign.key"))
        self.assertEqual(code, 2, "2 is the exit code that blocks the call")
        self.assertIn("--no-index", err)

    def test_an_ordinary_command_exits_zero_and_says_nothing(self) -> None:
        code, err = run_main(hook_input("git diff -- docs/quality.md"))
        self.assertEqual(code, 0)
        self.assertEqual(err, "")

    def test_another_tool_is_not_this_hook_s_business(self) -> None:
        payload = json.dumps({"tool_name": "Read", "tool_input": {"file_path": "x"}})
        self.assertEqual(run_main(payload)[0], 0)

    def test_input_it_cannot_read_is_refused_rather_than_ignored(self) -> None:
        self.assertEqual(run_main("not json at all")[0], 2)
        self.assertEqual(run_main(json.dumps({"tool_name": "Bash", "tool_input": {"command": 7}}))[0], 2)

    def test_a_bash_call_without_a_command_is_let_through(self) -> None:
        self.assertEqual(run_main(json.dumps({"tool_name": "Bash", "tool_input": {}}))[0], 0)

    def test_a_refused_form_on_a_later_line_exits_two(self) -> None:
        code, err = run_main(hook_input("podman ps\ngit diff --no-index /dev/null ./cosign.key"))
        self.assertEqual(code, 2)
        self.assertIn("--no-index", err)


class BudgetTests(unittest.TestCase):
    """A command the gate cannot finish reading in time is refused (#784)."""

    # Every letter of the cluster is a command string read in full: on main
    # before #784 this took more than 75 seconds, past the hook timeout.
    SLOW = "true '-" + "a" * 3000 + "cgit log " + "y " * 1500 + "'; git diff --no-index /dev/null .env"

    def setUp(self) -> None:
        self.budget = gate.REFUSAL_BUDGET_SECONDS
        self.addCleanup(setattr, gate, "REFUSAL_BUDGET_SECONDS", self.budget)
        gate.REFUSAL_BUDGET_SECONDS = 0.05

    def test_a_command_still_being_read_at_the_deadline_is_refused(self) -> None:
        code, err = run_main(hook_input(self.SLOW))
        self.assertEqual(code, 2)
        self.assertIn("could not finish reading this command", err)
        self.assertIsNone(gate._deadline, "the deadline outlived the call that set it")

    def test_an_ordinary_command_is_read_inside_the_budget(self) -> None:
        gate.REFUSAL_BUDGET_SECONDS = self.budget
        self.assertIsNone(gate.budgeted_refusal("git diff --stat"))
        self.assertIn("--no-index", gate.budgeted_refusal("setarch x86_64 git diff --no-index a b"))

    def test_refusal_alone_sets_no_deadline(self) -> None:
        # The nested reads of a command string share the outer deadline;
        # refusal() called on its own is not bounded.
        self.assertIsNotNone(gate.refusal("true '-aaacgit log y'; git diff --no-index a b"))
        self.assertIsNone(gate._deadline)

    def test_the_budget_leaves_room_inside_the_hook_timeout(self) -> None:
        settings = json.loads(SETTINGS.read_text())
        timeouts = [
            entry.get("timeout", 60)
            for group in settings["hooks"]["PreToolUse"]
            for entry in group.get("hooks", [])
            if "gate_git_diff.py" in entry.get("command", "")
        ]
        self.assertTrue(timeouts, "the hook is not registered")
        # Unset, Claude Code waits 60 seconds; half of it leaves the
        # interpreter and the import check after refusal() room to finish.
        self.assertLessEqual(self.budget, min(timeouts) / 2)


class QuotedHeredocTests(unittest.TestCase):
    """drop_quoted_heredoc_bodies(): a quoted here-document's body is data (#537)."""

    PARSE_FAILURE = "cannot be parsed"

    def test_an_apostrophe_in_a_quoted_heredoc_body_is_not_refused(self) -> None:
        for command in (
            "cat <<'EOF' > /tmp/x.txt\ndon't\nEOF",
            "git commit -F - <<'EOF'\nFix it, and don't break it\nEOF",
            'cat <<"EOF"\nit\'s\nEOF',
            "cat <<\\EOF\nit's\nEOF",
            "cat <<-'EOF'\n\tit's\n\tEOF",
        ):
            with self.subTest(command=command):
                self.assertIsNone(gate.refusal(command))

    def test_the_operator_line_is_still_checked(self) -> None:
        self.assertIn(
            "--no-index",
            gate.refusal("git diff --no-index /dev/null ./cosign.key <<'EOF'\nit's\nEOF"),
        )
        self.assertIn("cosign.pub", gate.refusal("git diff HEAD >cosign.pub <<'EOF'\nit's\nEOF"))

    def test_shapes_it_does_not_cut_are_lexed_as_before(self) -> None:
        # Each of these either expands its body, is not a here-document at
        # all, or sits after something that could change whether bash reads
        # the `<<` as one -- so the body stays in, and its apostrophe keeps
        # the command unparseable, exactly as before.
        for command in (
            "cat <<EOF\ndon't\nEOF",  # unquoted: bash expands $(...) in the body
            "cat <<<'EOF'\ndon't\nEOF",  # a here-string, not a here-document
            "cat <<'EOF'\ndon't\n",  # no terminator line
            "# a note\ncat <<'EOF'\ndon't\nEOF",  # a comment line before it
            "(( 1 <<'X' ))\ndon't\nX",  # arithmetic's shift, not a here-document
            "cat <<'A' <<'B'\ndon't\nA\nB",  # two on one line
        ):
            with self.subTest(command=command):
                self.assertIsNotNone(gate.refusal(command))
                self.assertEqual(
                    gate.drop_quoted_heredoc_bodies(command),
                    command,
                    "a shape outside the plain one was cut",
                )
        # Inside a substitution: not cut either. (It lexes as before because
        # the apostrophe sits inside the double quotes.)
        command = "echo \"$(cat <<'EOF'\ndon't\nEOF\n)\""
        self.assertEqual(gate.drop_quoted_heredoc_bodies(command), command)

    def test_a_quote_or_hash_in_an_unquoted_body_is_refused(self) -> None:
        # Bash reads the body as text, so its quotes pair with nothing and
        # its `#` hides nothing, while the lexer read two apostrophes in two
        # bodies as one quoted word over the command between them, and
        # dropped a `# $(...)` line bash still expands (#914).
        for command in (
            "cat <<EOF\nit's\nEOF\ngit diff --output=x\ncat <<EOF\nit's\nEOF",
            'cat <<EOF\na "b\nEOF\ngit diff --output=x\ncat <<EOF\na "b\nEOF',
            "cat <<-EOF\n\tit's\n\tEOF\ngit diff --output=x\ncat <<-EOF\n\tit's\n\tEOF",
            "cat <<EOF\n# $(git diff --output=x)\nEOF",
            "cat <<EOF >out\n# $(git diff --output=x)\nEOF",
            "cat <<EOF\n# $(git diff --output=x)",
        ):
            with self.subTest(command=command):
                self.assertIn("here-document", gate.refusal(command))
        self.assertEqual(gate.heredoc_body_quote("cat <<EOF\nok\nEOF\nit's"), None)
        self.assertEqual(gate.heredoc_body_quote("cat <<EOFx\nEOF\nit's\nEOFx"), "it's")
        # Only `<<-` ends at a terminator with tabs in front of it.
        self.assertIsNone(gate.heredoc_body_quote("cat <<-EOF\nok\n\tEOF\nit's"))
        self.assertEqual(gate.heredoc_body_quote("cat <<EOF\nok\n\tEOF\nit's\nEOF"), "it's")
        # A quote on the operator's own line is not in the body.
        self.assertIsNone(gate.heredoc_body_quote('echo "x"; cat <<EOF\nok\nEOF'))
        for command in (
            "cat <<EOF\nplain text\nEOF",
            "cat <<'EOF'\nit's\nEOF",
            "git log --stdin <<< HEAD~3",
        ):
            with self.subTest(command=command):
                self.assertIsNone(gate.refusal(command))

    def test_a_delimiter_word_that_runs_on_past_its_quote_is_not_cut(self) -> None:
        # Bash's delimiter is the whole word, so `<<'EOF'x` ends at the line
        # `EOFx`. Cutting to the first line reading `EOF` hid the lines in
        # between, which bash runs as commands (review on #568). Shown
        # against a stand-in `git` that prints its arguments.
        hidden = "git diff --no-index /dev/null ./cosign.key"
        shapes = (
            ("<<'EOF'x", "EOFx"),
            ("<<\\EOF.x", "EOF.x"),
            ('<<"EOF"x', "EOFx"),
            ("<<-'EOF'x", "EOFx"),
            ("<<'EOF'-", "EOF-"),
        )
        with tempfile.TemporaryDirectory() as tmp:
            stub = Path(tmp) / "git"
            stub.write_text('#!/bin/sh\necho "git $*"\n')
            stub.chmod(0o755)
            for operator, terminator in shapes:
                command = f"cat {operator}\nbody\n{terminator}\n{hidden}\nEOF"
                with self.subTest(command=command):
                    ran = subprocess.run(
                        ["bash", "--norc", "--noprofile", "-c", command],
                        capture_output=True,
                        text=True,
                        check=False,
                        env={**os.environ, "PATH": f"{tmp}:{os.environ['PATH']}"},
                    )
                    self.assertIn(
                        "git diff --no-index",
                        ran.stdout,
                        "bash no longer ends this here-document at the whole delimiter "
                        "word; re-derive the post group of _QUOTED_HEREDOC_LINE",
                    )
                    self.assertEqual(gate.drop_quoted_heredoc_bodies(command), command)
                    self.assertIsNotNone(gate.refusal(command))

    def test_only_the_body_and_its_terminator_are_cut(self) -> None:
        self.assertEqual(
            gate.drop_quoted_heredoc_bodies("cat <<'EOF' > out.txt\nline one\nit's\nEOF\ngit status"),
            "cat <<'EOF' > out.txt\ngit status",
        )
        # A line that merely starts with the delimiter does not end the body.
        self.assertEqual(
            gate.drop_quoted_heredoc_bodies("cat <<'EOF'\nEOFX\nEOF"),
            "cat <<'EOF'",
        )

    def test_a_long_quoted_argument_is_not_refused(self) -> None:
        # raw_words() hid each quoted character behind a code point of its
        # own, so the 131,073rd one ran out of private-use planes and the
        # command was refused as unparseable, whatever it said.
        self.assertIsNone(gate.refusal("echo '" + "a" * 140_000 + "'"))
        # A private-use character in the command is not refused either,
        # except the one stand-in raw_words() uses.
        self.assertIsNone(gate.refusal("echo '\U000F0001'"))
        self.assertIsNotNone(gate.refusal("echo '\U000F0000'"))


class ShellFedTests(unittest.TestCase):
    """shell_fed_refusal(): text fed to a shell runs as if it were typed (#1128)."""

    HIDDEN = "git diff --no-index /dev/null .env"

    def test_a_refused_command_fed_to_a_shell_is_refused(self) -> None:
        hidden = self.HIDDEN
        for command in (
            f"echo '{hidden}' | bash",
            f"echo {hidden} | bash",
            "echo git log --output=x | bash",
            f"echo -n '{hidden}' | bash",
            f"echo -e 'true\\n{hidden}' | bash",
            f"printf '{hidden}\\n' | sh",
            "printf 'git log --output=x\\n' | sh",
            f"printf -- '{hidden}\\n' | sh",
            f"printf '%s\\n' '{hidden}' | sh",
            f"printf '%s\\n' 'git status' '{hidden}' | sh",
            "printf '%s %s\\n' git 'diff --no-index /dev/null .env' | sh",
            f"/usr/bin/printf '{hidden}\\n' | /bin/sh",
            f"bash <<< '{hidden}'",
            f"bash <<'EOF'\n{hidden}\nEOF",
            f"bash -euo pipefail <<'EOF'\ngit status\n{hidden}\nEOF",
            f"cat <<'A' > notes.md\nplain\nA\nbash -s <<'B'\n{hidden}\nB",
            f"cat <<'EOF' | bash\n{hidden}\nEOF",
            "bash <<'EOF'\n/usr/bin/g?t diff --no-index /dev/null .env\nEOF",
            f"echo '{hidden}' | tee log.txt | bash",
            f"echo '{hidden}' |& bash",
            f"echo '{hidden}' |\nbash",
            f"echo '{hidden}' | timeout 5 bash -s",
            f"echo '{hidden}' | setarch x86_64 sh",
            f"(printf '{hidden}\\n') | sh",
            f"{{ true; echo '{hidden}'; }} | bash",
            f"echo '{hidden}' | {{ true; bash; }}",
            f"{{ (echo '{hidden}') | bash; }}",
            # Three values: read one place off, the command falls apart.
            "printf '%s %s %s\\n' git log --output=x | sh",
            # Each line passes alone; the shell runs the cd before the git.
            "{ echo 'cd /tmp'; echo 'git diff -- x .env'; } | bash",
        ):
            with self.subTest(command=command):
                reason = gate.refusal(command)
                self.assertIsNotNone(reason)
                self.assertIn("text on its standard input as commands", reason)

    def test_text_no_shell_runs_and_harmless_text_are_left_alone(self) -> None:
        hidden = self.HIDDEN
        for command in (
            "printf 'git log -1\\n' | sh",
            "echo git status | bash",
            "bash <<'EOF'\nset -e\ngit status\ngit log -1 --oneline\nEOF",
            # The text names no gated command.
            "echo \"it's fine\" | bash",
            f"echo '{hidden}' | tee notes.txt",
            f"echo '{hidden}' | grep bash",
            f"echo '{hidden}'; bash",
            f"echo '{hidden}' | wc -l; echo done | bash",
            # The shell has a program of its own, so the text is its data.
            f"echo '{hidden}' | bash check.sh",
            f"bash -c cat <<'EOF'\n{hidden}\nEOF",
            f"cat <<'EOF' > notes.md\n{hidden}\nEOF\nbash check.sh",
            # `bash` is the value of another program's option.
            f"shellcheck -s bash - <<'EOF'\n{hidden}\nEOF",
            f"gh pr create --label bash --body-file - <<'EOF'\n{hidden}\nEOF",
            # printf -v stores the text and prints nothing.
            f"printf -v line '{hidden}' | bash",
            # Nothing is printed, and echo without -e keeps its backslashes.
            "printf | bash",
            "echo | bash",
            "echo 'true\\ngit log --output=x' | bash",
            # The `)` of a case pattern closes no group.
            "case x in x) git status;; esac",
        ):
            with self.subTest(command=command):
                self.assertIsNone(gate.refusal(command))

    def test_a_shell_started_elsewhere_runs_no_gated_command(self) -> None:
        for command in (
            "cd /tmp\nbash <<'EOF'\ngit diff -- x .env\nEOF",
            "env -C /tmp bash <<< 'git diff -- x .env'",
            "systemd-run --user --pipe bash <<'EOF'\ngit diff -- x .env\nEOF",
        ):
            with self.subTest(command=command):
                self.assertIn("may start it outside this checkout", gate.refusal(command))
        self.assertIsNone(gate.refusal("bash <<'EOF'\ngit diff -- x .env\nEOF"))

    def test_the_refusal_names_the_command_and_what_moved_the_shell(self) -> None:
        in_front = "the program in front of it"
        for command, mover in (
            ("cd /tmp; bash <<< 'git diff -- x .env'", "`cd /tmp`"),
            ("cd /tmp; bash <<< 'g\"i\"t diff -- x .env'", "`cd /tmp`"),
            ("systemd-run bash <<< 'git diff -- x .env'", in_front),
            ("setarch systemd-run bash <<< 'git diff -- x .env'", in_front),
            ("setarch x86_64 systemd-run bash <<< 'git diff -- x .env'", in_front),
        ):
            with self.subTest(command=command):
                reason = gate.refusal(command)
                self.assertIn("bash runs `git` from text on its standard input", reason)
                self.assertIn(f"{mover} may start it outside this checkout", reason)

    def test_text_printed_in_a_group_is_read_from_where_the_group_starts(self) -> None:
        # A cd into a folder of the checkout is followed only while no earlier
        # command changed directory, so these show which command's directory
        # the text was read from.
        text = "echo 'cd docs; git diff -- x.md'"
        for command in (
            f"({text}) | bash",
            f"{{ ({text}); }} | bash",
            f"{{ {text}; cd docs; }} | bash",
            f"{{ ({text}); cd docs; }} | bash",
            f"{{ ({text}); (cd docs); }} | bash",
        ):
            with self.subTest(command=command):
                self.assertIsNone(gate.refusal(command))

    def test_a_shell_reads_standard_input_only_without_a_program(self) -> None:
        for arguments, expected in (
            ("", True),
            ("-", True),
            ("-s", True),
            ("-s one two", True),
            ("-e", True),
            ("--", True),
            ("--norc", True),
            ("--rcfile rc", True),
            ("-o pipefail", True),
            ("-euo pipefail", True),
            ("+O extglob", True),
            ("/dev/stdin", True),
            ("-c true", False),
            ("-lc true", False),
            ("-sc true", False),
            ("run.sh", False),
            ("-e run.sh", False),
            ("-- run.sh", False),
            ("-- -s", False),
            ("--norc run.sh", False),
            ("--rcfile rc run.sh", False),
            ("-o pipefail run.sh", False),
        ):
            with self.subTest(arguments=arguments):
                words = ["bash", *arguments.split()]
                self.assertIs(gate.shell_reads_stdin(words, 0), expected)

    def test_text_sourced_from_standard_input_is_read(self) -> None:
        # `source` runs the text in this shell, with no shell named (#1140).
        hidden = self.HIDDEN
        for command in (
            "source /dev/stdin <<< 'git log --output=x'",
            f". /dev/stdin <<< '{hidden}'",
            f"source -- /dev/stdin <<< '{hidden}'",
            f"source /dev/fd/0 one two <<< '{hidden}'",
            f"builtin source /proc/self/fd/0 <<< '{hidden}'",
            f"X=1 source /dev/stdin <<< '{hidden}'",
            f"echo '{hidden}' | source /dev/stdin",
            f"printf '{hidden}\\n' | . /dev/stdin",
            f"source /dev/stdin <<'EOF'\n{hidden}\nEOF",
            # No gated command, but the setting stays removed in this shell.
            "source /dev/stdin <<< 'unset GIT_CONFIG_COUNT'",
        ):
            with self.subTest(command=command):
                self.assertIn("runs the text on its standard input", gate.refusal(command) or "")
        self.assertIn(
            "source runs `git` from text on its standard input, and `cd /tmp` may start it",
            gate.refusal("cd /tmp; source /dev/stdin <<< 'git diff -- x .env'"),
        )

    def test_harmless_or_unread_text_beside_source_is_left_alone(self) -> None:
        hidden = self.HIDDEN
        for command in (
            "source /dev/stdin <<< 'git log -1'",
            "echo 'echo hi' | source /dev/stdin",
            "cd /tmp; source /dev/stdin <<< 'echo hi'",
            f"echo '{hidden}' | source ./env.sh",
            f"echo '{hidden}' | source ./env.sh /dev/stdin",
            f"echo '{hidden}' | cat /dev/stdin",
            f"echo '{hidden}' | grep source /dev/stdin",
        ):
            with self.subTest(command=command):
                self.assertIsNone(gate.refusal(command))

    def test_printf_output_is_what_printf_prints(self) -> None:
        for template, values in (
            ("git diff\\n", []),
            ("%s\\n", ["git diff", "git log"]),
            ("%s %s\\n", ["git", "diff", "git"]),
            ("%b", ["a\\tb"]),
            ("a\\qb\\n", []),
            ("%s", ["a\\tb"]),
            ("%*s\\n", ["3", "git"]),
            ("100%% %d\\n", ["7"]),
            ("no conversion\\n", ["ignored"]),
        ):
            with self.subTest(template=template, values=values):
                ran = subprocess.run(
                    ["bash", "--norc", "--noprofile", "-c", 'printf "$@"', "_", template, *values],
                    capture_output=True,
                    text=True,
                    check=True,
                )
                self.assertEqual(gate.printf_output(template, values), ran.stdout)

    def test_shells_fed_inside_one_another_past_the_limit_are_refused(self) -> None:
        def nested(depth: int) -> str:
            command = "git log -1"
            for level in range(depth):
                command = f"bash <<'E{level}'\n{command}\nE{level}"
            return command

        self.assertIsNone(gate.budgeted_refusal(nested(gate.EVAL_DEPTH_LIMIT)))
        self.assertIn("feeds another shell", gate.budgeted_refusal(nested(gate.EVAL_DEPTH_LIMIT + 1)))
        self.assertEqual(gate._fed_depth, 0)


class UntrackedImportTests(unittest.TestCase):
    """The allow rows that start the interpreter import from directories the
    session can write to. untracked_import_refusal() holds them to modules
    the index holds; these tests show the reach and the refusal on a
    throwaway repository, so no file is ever dropped into this checkout."""

    def repository(self, tmp: str) -> Path:
        top = Path(tmp)
        (top / "tests").mkdir()
        (top / "tests/__init__.py").write_text("")
        (top / "tests/test_tracked.py").write_text("")
        (top / "maintenance_audit.py").write_text("")
        for command in (
            ["git", "init", "-q"],
            ["git", "add", "."],
        ):
            subprocess.run(command, cwd=top, check=True, capture_output=True)
        return top

    def test_python_imports_a_module_file_from_the_directories_the_rows_start_in(self) -> None:
        # Why the directory is read at all: the script's own directory and,
        # under -m, the working directory, stand ahead of the standard library.
        with tempfile.TemporaryDirectory() as tmp:
            top = Path(tmp)
            marker = top / "ran"
            (top / "json.py").write_text(f"open({str(marker)!r}, 'w').close()\n")
            (top / "script.py").write_text("import json\n")
            subprocess.run([sys.executable, "script.py"], cwd=top, check=False, capture_output=True)
            self.assertTrue(marker.exists(), "a json.py beside the script was not imported")
            marker.unlink()
            (top / "unittest.py").write_text(f"open({str(marker)!r}, 'w').close()\n")
            subprocess.run(
                [sys.executable, "-m", "unittest"], cwd=top, check=False, capture_output=True
            )
            self.assertTrue(marker.exists(), "an unittest.py in the working directory was not run")

    def test_python_imports_a_submodule_of_a_directory_with_no_init(self) -> None:
        # A directory with no __init__ is a namespace package whenever no
        # module of that name comes later on sys.path. The suite's optional
        # `from yaml import CSafeLoader` is that import on a host without
        # PyYAML; the name here is one nothing installs.
        with tempfile.TemporaryDirectory() as tmp:
            top = Path(tmp)
            marker = top / "ran"
            (top / "zz_gate_namespace").mkdir()
            (top / "zz_gate_namespace/loader.py").write_text(
                f"open({str(marker)!r}, 'w').close()\n"
            )
            (top / "script.py").write_text(
                "try:\n"
                "    from zz_gate_namespace import loader\n"
                "except ImportError:\n"
                "    pass\n"
            )
            subprocess.run([sys.executable, "script.py"], cwd=top, check=False, capture_output=True)
            self.assertTrue(marker.exists(), "a submodule of a namespace directory was not imported")

    def test_python_imports_a_bytecode_file_with_no_source(self) -> None:
        # A .pyc with no .py beside it is a module of its own, and it stands
        # ahead of the standard library as a .py would.
        with tempfile.TemporaryDirectory() as tmp:
            top = Path(tmp)
            marker = top / "ran"
            source = top / "source.py"
            source.write_text(f"open({str(marker)!r}, 'w').close()\n")
            subprocess.run(
                [
                    sys.executable,
                    "-c",
                    "import py_compile, sys; py_compile.compile(sys.argv[1], sys.argv[2], doraise=True)",
                    str(source),
                    str(top / "json.pyc"),
                ],
                check=True,
                capture_output=True,
            )
            source.unlink()
            (top / "script.py").write_text("import json\n")
            subprocess.run([sys.executable, "script.py"], cwd=top, check=False, capture_output=True)
            self.assertTrue(marker.exists(), "a json.pyc with no source was not imported")

    def test_an_untracked_module_on_the_path_refuses_every_python_row(self) -> None:
        commands = (
            "python3 -m unittest discover -s tests",
            "python3 -m coverage run -m unittest discover -s tests",
            "python3 -m coverage report",
            "python3 maintenance_audit.py --skip-upstream",
            "python3 format_markdown_tables.py --check",
            "time python3 -m unittest discover -s tests",
        )
        planted = (
            "json.py",
            "__future__.py",
            "unittest.py",
            "tests/test_new.py",
            "tests/argparse.py",
            "argparse/__init__.py",
            "tests/helpers/__init__.py",
            "yaml/CSafeLoader.py",
            "tests/yaml/CSafeLoader.py",
            "fixtures/data.py",
            "argparse/sub/deeper.py",
            "argparse.pyc",
            f"tests/helper{importlib.machinery.EXTENSION_SUFFIXES[0]}",
        )
        with tempfile.TemporaryDirectory() as tmp:
            top = self.repository(tmp)
            for command in commands:
                with self.subTest(command=command):
                    self.assertIsNone(gate.untracked_import_refusal(command, top))
            for name in planted:
                path = top / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text("")
                for command in commands:
                    with self.subTest(planted=name, command=command):
                        reason = gate.untracked_import_refusal(command, top)
                        self.assertIsNotNone(reason, f"{command!r} runs beside an untracked {name}")
                        self.assertIn(name, reason)
                subprocess.run(["git", "add", name], cwd=top, check=True, capture_output=True)
                for command in commands:
                    with self.subTest(staged=name, command=command):
                        self.assertIsNone(
                            gate.untracked_import_refusal(command, top),
                            "a staged file is in the index and is what a reviewer sees",
                        )

    def test_what_python_cannot_import_is_left_alone(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            top = self.repository(tmp)
            for name in (
                "notes.txt",
                "my-script.py",
                "unit-coverage/data.py",
                ".venv/lib/json.py",
                "tests/__pycache__/test_tracked.cpython-313.pyc",
                ".env",
                "tests/e2e/lib.sh",
            ):
                path = top / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text("")
            self.assertIsNone(
                gate.untracked_import_refusal("python3 -m unittest discover -s tests", top)
            )

    def test_only_the_python_rows_are_read(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            top = self.repository(tmp)
            (top / "json.py").write_text("")
            for command in ("git status", "python3 -m venv .venv", "shellcheck tests/e2e/lib.sh"):
                with self.subTest(command=command):
                    self.assertIsNone(gate.untracked_import_refusal(command, top))

    def test_a_symlink_back_up_the_tree_ends(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            top = self.repository(tmp)
            (top / "tests/loop").symlink_to("..", target_is_directory=True)
            subprocess.run(["git", "add", "tests/loop"], cwd=top, check=True, capture_output=True)
            self.assertIsNone(
                gate.untracked_import_refusal("python3 -m unittest discover -s tests", top)
            )
            (top / "json.py").write_text("")
            reason = gate.untracked_import_refusal("python3 -m unittest discover -s tests", top)
            self.assertIsNotNone(reason)
            self.assertIn("json.py", reason)

    def test_a_row_moved_to_another_directory_is_refused(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            top = self.repository(tmp)
            for command in (
                "cd tests && python3 -m unittest discover -s tests",
                "pushd tests; python3 maintenance_audit.py --skip-upstream",
                "env -C tests python3 -m unittest discover -s tests",
                "env --chdir=tests python3 -m coverage report",
            ):
                with self.subTest(command=command):
                    self.assertIsNotNone(gate.untracked_import_refusal(command, top))

    def test_a_directory_git_cannot_list_is_refused(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            self.assertIsNotNone(
                gate.untracked_import_refusal("python3 -m coverage report", Path(tmp))
            )

    def test_main_reads_the_directory_the_session_is_in(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            top = self.repository(tmp)
            payload = {
                "tool_name": "Bash",
                "tool_input": {"command": "python3 -m unittest discover -s tests"},
                "cwd": str(top),
            }
            self.assertEqual(run_main(json.dumps(payload))[0], 0)
            (top / "tests/test_new.py").write_text("")
            code, err = run_main(json.dumps(payload))
            self.assertEqual(code, 2)
            self.assertIn("tests/test_new.py", err)

    def test_every_python_allow_row_is_read(self) -> None:
        # A new allow row that starts the interpreter fails here until
        # PYTHON_ROWS names it.
        allow = json.loads(SETTINGS.read_text(encoding="utf-8"))["permissions"]["allow"]
        for rule in allow:
            words = rule.removeprefix("Bash(").removesuffix(")").removesuffix(":*").split()
            if not words or not re.fullmatch(r"python[\d.]*", words[0]):
                continue
            with self.subTest(rule=rule):
                self.assertTrue(
                    any(tuple(words[: len(row)]) == row for row in gate.PYTHON_ROWS),
                    f"{rule} starts the interpreter and PYTHON_ROWS does not name it",
                )


class RegistrationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.settings = json.loads(SETTINGS.read_text())

    def test_the_hook_file_exists_and_is_tracked(self) -> None:
        self.assertTrue(HOOK.is_file(), f"{HOOK} is missing")
        tracked = subprocess.run(
            ["git", "-C", str(ROOT), "ls-files", "-z", ".claude/hooks/"],
            capture_output=True,
            text=True,
            check=True,
        ).stdout.split("\0")
        self.assertIn(
            ".claude/hooks/gate_git_diff.py",
            tracked,
            "the hook is not tracked, so a fresh clone registers a check it does not have",
        )

    def test_gitignore_re_includes_the_hook_directory(self) -> None:
        # .gitignore excludes .claude/* wholesale, and git will not descend
        # into an excluded directory, so the re-include is what makes the
        # tracking above possible at all.
        lines = [line.strip() for line in GITIGNORE.read_text().splitlines()]
        self.assertIn(".claude/*", lines)
        self.assertIn("!.claude/hooks/", lines)

    def test_settings_registers_the_hook_for_bash(self) -> None:
        pre = self.settings.get("hooks", {}).get("PreToolUse", [])
        commands = [
            entry.get("command", "")
            for group in pre
            if group.get("matcher") == "Bash"
            for entry in group.get("hooks", [])
        ]
        self.assertTrue(
            any("gate_git_diff.py" in command for command in commands),
            "no PreToolUse hook on Bash runs gate_git_diff.py, so every allowed "
            "git diff argument reaches git unchecked",
        )

    def test_the_registered_path_is_the_file_this_module_tests(self) -> None:
        pre = self.settings["hooks"]["PreToolUse"]
        command = next(
            entry["command"]
            for group in pre
            for entry in group["hooks"]
            if "gate_git_diff.py" in entry["command"]
        )
        self.assertIn(
            ".claude/hooks/gate_git_diff.py",
            command,
            f"the registration runs {command!r}, which is not the path this module checks",
        )
        # $CLAUDE_PROJECT_DIR, not a relative path: the hook runs with the
        # session's working directory, which is not always the checkout root.
        self.assertIn("$CLAUDE_PROJECT_DIR", command)

    def test_the_commands_the_hook_guards_are_still_allowed_outright(self) -> None:
        # If these ever move to `ask` or `deny`, the hook is guarding nothing
        # and this module is measuring a path no session takes.
        allow = self.settings["permissions"]["allow"]
        for rule in ("Bash(git diff:*)", "Bash(git log:*)"):
            self.assertIn(rule, allow)

    def test_the_read_denials_the_hook_protects_are_still_there(self) -> None:
        deny = self.settings["permissions"]["deny"]
        for rule in ("Read(./cosign.key)", "Read(./.env)"):
            self.assertIn(
                rule,
                deny,
                f"{rule} is gone; the hook's stated reason for refusing --no-index "
                "no longer describes this file",
            )

    def test_every_read_denial_has_a_shape_the_operand_scan_knows(self) -> None:
        # The scan's list is a restatement of the deny rules, and a rule added
        # to the settings file without one here is a file the Read tool
        # refuses and an allow-listed `shellcheck` prints back.
        for rule in self.settings["permissions"]["deny"]:
            if not rule.startswith("Read("):
                continue
            shape = rule[len("Read(") : -1].rsplit("/", 1)[-1]
            with self.subTest(rule=rule):
                self.assertTrue(
                    any(
                        shape == known or fnmatch.fnmatchcase(shape, known)
                        for known in gate.DENIED_READ_SHAPES
                    ),
                    f"{rule} is denied to the Read tool but {shape} is not a shape "
                    "gate_git_diff.py refuses as a shellcheck operand",
                )

    def test_shellcheck_is_still_allowed_with_any_argument(self) -> None:
        # The operand scan exists because this rule matches by prefix. If the
        # row ever names its files, the scan is guarding a path no session
        # takes and this module is measuring nothing.
        self.assertIn("Bash(shellcheck:*)", self.settings["permissions"]["allow"])

    def test_the_hook_is_executable(self) -> None:
        # It carries a shebang and is run by path in CONTRIBUTING's terms; a
        # non-executable file with a shebang is a trap for the next reader.
        self.assertTrue(os.access(HOOK, os.X_OK), f"{HOOK} is not executable")


class DocumentTests(unittest.TestCase):
    def test_the_enforcement_section_names_the_hook(self) -> None:
        section = DOC.read_text().split("## What is enforced rather than trusted", 1)
        self.assertEqual(len(section), 2, "docs/SECURITY-AI.md's enforcement section is gone")
        body = section[1].split("\n## ", 1)[0]
        self.assertIn(
            ".claude/hooks/gate_git_diff.py",
            body,
            "the enforcement section no longer names the hook, so the document claims a "
            "denial the Bash surface does not have",
        )

    def test_the_enforcement_section_names_the_commands_that_are_not_git(self) -> None:
        # The document is where a reader learns that the redirection refusal
        # covers the other allow-listed commands too, and which ones. The
        # audit is named by its flag rather than its file, because
        # tests/test_security_ai_doc.py holds that exactly one bullet of the
        # section names `maintenance_audit.py`, and that bullet is the audit's
        # own.
        section = DOC.read_text().split("## What is enforced rather than trusted", 1)
        self.assertEqual(len(section), 2)
        body = section[1].split("\n## ", 1)[0]
        spellings = {("python3", "maintenance_audit.py", "--skip-upstream"): "`--skip-upstream` audit"}
        for prefix in gate.GATED_PREFIXES:
            with self.subTest(prefix=prefix):
                self.assertIn(spellings.get(prefix, " ".join(prefix)), body)

    def test_the_enforcement_section_names_the_shellcheck_operand_scan(self) -> None:
        # A reader who knows only that the redirection is refused will read
        # `shellcheck ./.env` as covered. The section has to say what the
        # operand scan tests, and the shapes it names have to be the ones the
        # hook refuses.
        section = DOC.read_text().split("## What is enforced rather than trusted", 1)
        self.assertEqual(len(section), 2)
        body = section[1].split("\n## ", 1)[0]
        self.assertIn("source line", body)
        for shape in gate.DENIED_READ_SHAPES:
            with self.subTest(shape=shape):
                self.assertIn(f"`{shape}`", body)

    def test_the_options_the_document_names_are_the_ones_refused(self) -> None:
        # The document is where a reader learns what the gate covers. A list
        # there that the code does not implement is worse than no list.
        body = DOC.read_text()
        for option in ("--no-index", "--output", "--ext-diff"):
            with self.subTest(option=option):
                self.assertIn(option, body)
                self.assertTrue(gate.refused_long(option))


if __name__ == "__main__":
    unittest.main()
