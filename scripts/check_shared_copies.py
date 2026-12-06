#!/usr/bin/env python3
"""Check sibling repositories' copies of a shared file against this one.

The nightly `shared-copies` job in .github/workflows/nightly-compliance.yml
compares each sibling repository's copy of
`tests/fixtures/gate-refusal-corpus.json` with the file held here. A change
here lands in this repository first and in each sibling a sync pull request
later, so a strict "equals the current file" rule leaves the job red for as
long as a sync is in flight (#966).

A copy passes when its sha256 equals the current file's, or equals any version
of the file committed here within the last `--days` days (7 by default). It
fails only when it equals none of them.

The workflow fetches each copy's digest with `gh api` and writes one
`<label> <sha256>` line per copy on stdin; a copy that could not be fetched
is written as `<label> missing` and matches nothing. This script holds only
the comparison, so a test can run it against a repository built for the case.

Exit status: 0 when every copy passes, 1 when a copy is stale, 2 when the
comparison could not be made (no full git history, a missing file, a
malformed input line). Failures are printed as `::error::` annotations.
"""

from __future__ import annotations

import argparse
import hashlib
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

DEFAULT_PATH = "tests/fixtures/gate-refusal-corpus.json"
DEFAULT_DAYS = 7


class ComparisonError(Exception):
    """The comparison could not be made, as opposed to a copy being stale."""


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def git(root: Path, *args: str) -> bytes:
    try:
        return subprocess.run(["git", "-C", str(root), *args], capture_output=True, check=True).stdout
    except (OSError, subprocess.CalledProcessError) as exc:
        raise ComparisonError(f"git {' '.join(args)} failed in {root}: {exc}") from exc


def accepted_digests(root: Path, path: str, days: int, now: datetime) -> dict[str, str]:
    """Map each digest a copy may carry to where it comes from.

    That is the file as it stands in the working tree, plus every version
    committed (by committer date) in the `days` days before `now`. A commit
    that deleted the file holds no version of it and is skipped.
    """
    if git(root, "rev-parse", "--is-shallow-repository").strip() == b"true":
        raise ComparisonError("this checkout is shallow, so the last days of history are missing; fetch with fetch-depth: 0")
    accepted = {sha256_hex((root / path).read_bytes()): "the current file"}
    since = (now - timedelta(days=days)).isoformat(timespec="seconds")
    log = git(root, "log", f"--since={since}", "--diff-filter=AM", "--format=%H", "--", path)
    for commit in log.decode().split():
        accepted.setdefault(sha256_hex(git(root, "show", f"{commit}:{path}")), f"commit {commit[:12]}")
    return accepted


def parse_copies(text: str) -> list[tuple[str, str]]:
    """Read `<label> <sha256-or-missing>` lines; blank lines are ignored."""
    copies = []
    for line in text.splitlines():
        fields = line.split()
        if not fields:
            continue
        if len(fields) != 2:
            raise ComparisonError(f"expected '<label> <sha256>', got {line!r}")
        copies.append((fields[0], fields[1]))
    return copies


def stale_copies(copies: list[tuple[str, str]], accepted: dict[str, str]) -> list[tuple[str, str]]:
    return [(label, got) for label, got in copies if got not in accepted]


def main(argv: list[str] | None = None, stdin=None, now: datetime | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--root", default=".", help="the checkout holding the original file")
    parser.add_argument("--path", default=DEFAULT_PATH, help="the shared file, relative to --root")
    parser.add_argument("--days", type=int, default=DEFAULT_DAYS, help="how many days of earlier versions still pass")
    args = parser.parse_args(argv)
    now = now or datetime.now(timezone.utc)
    try:
        accepted = accepted_digests(Path(args.root), args.path, args.days, now)
        copies = parse_copies((stdin or sys.stdin).read())
    except (ComparisonError, OSError) as exc:
        print(f"::error::cannot compare the copies: {exc}")
        return 2
    current = next(iter(accepted))  # the current file is always inserted first
    stale = stale_copies(copies, accepted)
    for label, got in stale:
        print(
            f"::error::{label} {args.path} is {got}; it matches neither the current file ({current}) "
            f"nor any of the {len(accepted) - 1} other versions committed in the last {args.days} days"
        )
    return 1 if stale else 0


if __name__ == "__main__":
    sys.exit(main())
