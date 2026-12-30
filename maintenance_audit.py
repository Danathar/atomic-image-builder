#!/usr/bin/env python3
from __future__ import annotations

import argparse
import hashlib
import http.client
import json
import os
import re
import subprocess
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from atomic_image_builder import (
    ACTION_PINS,
    ACTION_REF_PINS,
    BLUEBUILD_CLI_INSTALLER_IMAGE_DIGEST,
    BLUEBUILD_CLI_INSTALLER_IMAGE_REPO,
    BLUEBUILD_CLI_INSTALLER_IMAGE_TAG,
    BOOTC_IMAGE_BUILDER_IMAGE_DIGEST,
    BOOTC_IMAGE_BUILDER_IMAGE_REPO,
    BOOTC_IMAGE_BUILDER_IMAGE_TAG,
    COSIGN_COMPATIBILITY_FLOOR,
    UNIVERSAL_BLUE_BREW_IMAGE_DIGEST,
    UNIVERSAL_BLUE_BREW_IMAGE_REPO,
    UNIVERSAL_BLUE_BREW_IMAGE_TAG,
)

TEMPLATE_SOURCES: list[tuple[str, str]] = [
    ("template_snapshots/containerfile/.template-source", "template_snapshots/containerfile/.github/workflows/build.yml"),
    ("template_snapshots/bluebuild/.template-source", "template_snapshots/bluebuild/.github/workflows/build.yml"),
]
WORKFLOW_DIRS: tuple[Path, ...] = (
    Path(".github/workflows"),
    Path("template_snapshots/containerfile/.github/workflows"),
    Path("template_snapshots/bluebuild/.github/workflows"),
)
CONTAINERFILE = Path("Containerfile")
# The recommended wrapper install (README.md, docs/installing.md) fetches this
# asset from `releases/latest`, so the release, not `main`, decides which
# wrapper a new user runs as root with their GitHub login forwarded into it.
# Spelled out rather than imported from the formula script, which records the
# same slug: snapshot_drift_issue.py imports this module, and its step harness
# copies exactly the chain it needs. A test ties the slug to the docs' URL.
WRAPPER_RELEASE_REPO = "Danathar/atomic-image-builder"
WRAPPER_SOURCE = Path("contrib/aib")
WRAPPER_ASSET = "aib"
# The install pipes this into `sha256sum -c`, so it has to exist and name the
# downloaded `aib` with the right digest, or the install fails before the
# wrapper is ever run. publish-wrapper.yml writes it with `sha256sum aib`.
WRAPPER_CHECKSUM_ASSET = "aib.sha256"
WRAPPER_CHECKSUM_LINE_RE = re.compile(r"^(?P<digest>[0-9a-f]{64})\s+\*?(?P<name>\S+)$")
# `curl … -o <dest> <url>`, after backslash continuations are folded, and the
# `"<digest>  <dest>"` line that pins what that download must contain. Both
# forms the Containerfile uses -- `echo "…" >` and `printf '%s\n' "…" …` --
# quote the pair the same way, so one pattern reads both.
PINNED_DOWNLOAD_RE = re.compile(r"curl\s[^\n]*?-o\s+(?P<dest>\S+)\s+(?P<url>https://\S+)")
PINNED_DIGEST_RE = re.compile(r'"(?P<digest>[0-9a-f]{64})\s+(?P<dest>[^"\s]+)"')
REVISION_RE = re.compile(r"^[0-9a-f]{40}$")
GITHUB_REPO_URL_RE = re.compile(r"^(?:https://|git@)github\.com[/:](?P<slug>[^/]+/[^/]+?)(?:\.git)?/?$")
# Above this many commits behind, snapshot drift stops being routine upstream
# movement and becomes neglect, and goes back to failing the audit. The four
# runs that motivated #129 were 2, 3, 4 and 1 commits behind; this is roughly
# a season of unattended drift, not a week of it.
SNAPSHOT_DRIFT_FAILURE_COMMITS = 25
# Every urlopen() in this module passes this. It has been 20 since
# github_api_json() was written; a name rather than a literal so a test can
# shrink it and hit a real hanging socket instead of a patched urlopen.
NETWORK_TIMEOUT_SECONDS = 20
# The subprocess calls beside those urlopen() calls had no timeout at all, so
# a hung git or gh held the weekly job open until GitHub's own six-hour limit
# killed it. Generous, because these are real network round trips on a shared
# runner -- this is a hang guard, not a latency budget.
SUBPROCESS_TIMEOUT_SECONDS = 120
# What a request can raise that is neither an HTTP status nor a URLError.
# urllib wraps a failure to *connect* in URLError, but once the socket is up
# a read that times out is builtins.TimeoutError and a peer that drops the
# connection is ConnectionResetError -- both OSError, neither URLError -- and
# a response cut short mid-body is http.client.IncompleteRead, which is not an
# OSError at all. Every helper below caught URLError only, so one slow read
# from api.github.com or ghcr.io escaped every caller's RuntimeError handling
# and took the weekly audit down with a traceback instead of an advisory (#350).
NETWORK_ERRORS = (OSError, http.client.HTTPException)
# Every media type a registry may answer a manifest request with. Asking for
# all four matters: ghcr.io serves the brew payload as an OCI image index, and
# a request that does not accept indexes is answered with a converted
# single-platform manifest whose digest is not the one a `COPY --from=` would
# resolve -- so the check would report drift on every run.
OCI_MANIFEST_ACCEPT = ", ".join(
    (
        "application/vnd.oci.image.index.v1+json",
        "application/vnd.docker.distribution.manifest.list.v2+json",
        "application/vnd.oci.image.manifest.v1+json",
        "application/vnd.docker.distribution.manifest.v2+json",
    )
)
USER_AGENT = "atomic-image-builder-maintenance-audit"
# How a pin advisory says something other than "refresh this pin".
# snapshot_drift_issue.py reads them to keep such an advisory out of the
# tracking issue, so the wording has one home. Every check that could not be
# made starts with the first one.
UNCHECKED_PREFIX = "Unable to "
UNKNOWN_DIRECTION = "the direction of the difference is unknown"
REFRESH_WOULD_DOWNGRADE = "refreshing to it would downgrade the action"
# The `key="value"` pairs of a `WWW-Authenticate: Bearer ...` challenge.
BEARER_CHALLENGE_PARAM_RE = re.compile(r'(\w+)="([^"]*)"')
USES_RE = re.compile(r"^\s*(?:-\s*)?uses:\s+([^@\s]+)@([^\s#]+)")
VERSION_TAG_RE = re.compile(r"^v(\d+)(?:\.(\d+))?(?:\.(\d+))?$")
# The three ways this repository's own workflows install a tool at a version:
# a GitHub release download, `pip install name==version` and
# `gem install name -v version`.
RELEASE_DOWNLOAD_RE = re.compile(r"https://github\.com/(?P<name>[\w.-]+/[\w.-]+)/releases/download/(?P<version>v?\d[\w.]*)/")
PIP_PIN_RE = re.compile(r"(?<!\S)(?P<name>[A-Za-z][\w.-]*)==(?P<version>\d[\w.]*)")
GEM_PIN_RE = re.compile(r"\bgem install (?P<name>[\w-]+) -v (?P<version>\d[\w.]*)")
SETUP_PYTHON_RE = re.compile(r"""^\s*python-version:\s*["']?(\d+)\.(\d+)""")
# A release worth advising: no pre-release or development suffix.
FINAL_VERSION_RE = re.compile(r"\d+(?:\.\d+){0,2}")
REQUIRES_CLAUSE_RE = re.compile(r"\s*(~=|==|!=|>=|<=|>|<)\s*(\d+(?:\.\d+)*)(\.\*)?\s*")


@dataclass(frozen=True)
class TemplateSource:
    repo: str
    revision: str


def parse_version_tag(tag: str) -> tuple[int, int, int] | None:
    match = VERSION_TAG_RE.fullmatch(tag)
    if not match:
        return None
    major, minor, patch = (int(part) if part is not None else 0 for part in match.groups())
    return (major, minor, patch)


def version_tag_precision(tag: str) -> int | None:
    match = VERSION_TAG_RE.fullmatch(tag)
    if not match:
        return None
    groups = match.groups()
    if groups[2] is not None:
        return 3
    if groups[1] is not None:
        return 2
    return 1


def is_newer_version_available(current_tag: str, latest_tag: str) -> bool:
    current_version = parse_version_tag(current_tag)
    latest_version = parse_version_tag(latest_tag)
    precision = version_tag_precision(current_tag)
    if current_version is None or latest_version is None or precision is None:
        return False
    if precision == 1:
        return latest_version[0] > current_version[0]
    if precision == 2:
        return latest_version[:2] > current_version[:2]
    return latest_version > current_version


def load_template_source(path: Path) -> TemplateSource:
    data: dict[str, str] = {}
    text = path.read_text()
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        data[key.strip()] = value.strip()
    repo = data.get("repo", "")
    revision = data.get("revision", "")
    if not repo:
        raise ValueError(f"{path} is missing repo=")
    if not REVISION_RE.fullmatch(revision):
        raise ValueError(f"{path} has an invalid revision=")
    return TemplateSource(repo=repo, revision=revision)


def iter_workflow_action_refs(text: str) -> list[tuple[str, str]]:
    refs: list[tuple[str, str]] = []
    for raw_line in text.splitlines():
        match = USES_RE.match(raw_line)
        if match:
            refs.append(match.groups())
    return refs


def iter_local_workflow_paths(repo_root: Path) -> list[Path]:
    paths: set[Path] = set()
    for workflow_dir in WORKFLOW_DIRS:
        directory = repo_root / workflow_dir
        if not directory.is_dir():
            continue
        paths.update(directory.rglob("*.yml"))
        paths.update(directory.rglob("*.yaml"))
    return sorted(paths)


def audit_pin_table_shapes(
    actions: Mapping[str, tuple[str, str]] = ACTION_PINS,
    ref_pins: Mapping[str, tuple[str, str]] = ACTION_REF_PINS,
) -> list[str]:
    """Check that every pin table value is a commit SHA rather than a ref.

    The rest of the pin checking compares a workflow's ref to the table and
    reports a disagreement, which says nothing about what the table holds. Its
    consumer, pin_action_uses_line(), emits that value verbatim, so a table
    entry holding a tag or a branch name is a floating ref written into every
    repository the tool touches, and it is self-consistent: the workflow text
    would match it and the audit would pass.

    ACTION_REF_PINS matters more here than its size suggests. It exists only for
    the patching path, and most of its targets appear in no workflow this audit
    reads, so nothing else offline would see a bad value in it at all.

    A failure rather than an advisory: this is the repository contradicting its
    own invariant, and it is fixable here.
    """
    findings: list[str] = []
    for action, (sha, label) in sorted(actions.items()):
        if not REVISION_RE.fullmatch(sha):
            findings.append(
                f"ACTION_PINS entry {action} is pinned to {sha!r} (labelled {label}), which is not a 40-character commit SHA."
            )
    for key, (sha, label) in sorted(ref_pins.items()):
        if not REVISION_RE.fullmatch(sha):
            findings.append(
                f"ACTION_REF_PINS entry {key} is pinned to {sha!r} (labelled {label}), which is not a 40-character commit SHA."
            )
    return findings


def audit_local_snapshot(repo_root: Path) -> list[str]:
    findings: list[str] = audit_pin_table_shapes()
    for source_rel, workflow_rel in TEMPLATE_SOURCES:
        source_path = repo_root / source_rel
        workflow_path = repo_root / workflow_rel
        if not source_path.is_file():
            findings.append(f"Missing template metadata file: {source_path}")
        else:
            try:
                load_template_source(source_path)
            except (OSError, ValueError) as exc:
                findings.append(str(exc))
        if not workflow_path.is_file():
            findings.append(f"Missing template workflow file: {workflow_path}")
    for workflow_path in iter_local_workflow_paths(repo_root):
        try:
            workflow_text = workflow_path.read_text()
        except OSError as exc:
            findings.append(f"Unable to read {workflow_path}: {exc}")
            continue

        for action, ref in iter_workflow_action_refs(workflow_text):
            pin = ACTION_REF_PINS.get(f"{action}@{ref}") or ACTION_PINS.get(action)
            if pin is None:
                findings.append(f"Workflow action {action}@{ref} in {workflow_path} is not covered by ACTION_PINS or ACTION_REF_PINS.")
                continue
            sha, _label = pin
            if ref != sha:
                findings.append(
                    f"Workflow action {action}@{ref} in {workflow_path} does not match the pin table SHA {sha}."
                )
    return findings


def query_remote_head(repo: str) -> str:
    try:
        proc = subprocess.run(
            ["git", "ls-remote", repo, "HEAD"],
            capture_output=True,
            text=True,
            check=False,
            timeout=SUBPROCESS_TIMEOUT_SECONDS,
        )
    except subprocess.TimeoutExpired as exc:
        # Not an OSError and not a CalledProcessError; without this it escapes
        # every caller's handling and takes the audit down with a traceback.
        raise RuntimeError(f"git ls-remote timed out after {SUBPROCESS_TIMEOUT_SECONDS}s") from exc
    if proc.returncode != 0:
        detail = "\n".join(part for part in [proc.stdout, proc.stderr] if part).strip()
        raise RuntimeError(detail or "git ls-remote failed")
    line = next((raw.strip() for raw in proc.stdout.splitlines() if raw.strip()), "")
    sha = line.split()[0] if line else ""
    if not REVISION_RE.fullmatch(sha):
        raise RuntimeError(f"Unexpected ls-remote output: {line or 'empty output'}")
    return sha


def github_repo_slug(url: str) -> str | None:
    # The compare API needs "owner/repo"; .template-source records a clone URL.
    match = GITHUB_REPO_URL_RE.match(url.strip())
    return match.group("slug") if match else None


@dataclass(frozen=True)
class SnapshotDrift:
    message: str
    blocking: bool
    # False when the compare API failed, so the message lacks the commit count
    # a working call puts in it. snapshot_drift_issue.py reads that as a
    # partial comparison rather than as drift that changed.
    counted: bool = True


def describe_snapshot_drift(source: TemplateSource, head: str) -> SnapshotDrift:
    # Mostly an advisory, so it has to carry enough to triage without a
    # checkout: three commits behind is an ordinary week, eighty is a snapshot
    # nobody has looked at since spring, and only one of those is worth
    # interrupting anything for. Same reasoning as describe_pin_drift(), and
    # the same direction check -- an upstream branch can be force-pushed
    # backwards, and "refresh to HEAD" would then be a downgrade.
    #
    # Only a straightforwardly stale snapshot can block. Backwards and diverged
    # upstreams need eyes before anyone refreshes anything, and failing the job
    # on them would be demanding an action this cannot say is correct. Same for
    # a count we could not obtain: blocking on an unknown is how a rate limit
    # becomes a red weekly audit.
    prefix = (
        "Bundled template snapshot trails upstream HEAD: "
        f"pinned {source.revision[:12]}, upstream {head[:12]}"
    )
    slug = github_repo_slug(source.repo)
    comparison = None
    counted = True
    if slug is not None:
        try:
            comparison = query_github_comparison(slug, source.revision, head)
        except RuntimeError:
            counted = False
    if comparison is None:
        return SnapshotDrift(f"{prefix}. Refresh the snapshot and review pin updates.", False, counted)
    status, ahead, behind = comparison
    if status == "ahead":
        if ahead >= SNAPSHOT_DRIFT_FAILURE_COMMITS:
            return SnapshotDrift(
                f"{prefix}, {ahead} commit(s) newer -- past the {SNAPSHOT_DRIFT_FAILURE_COMMITS}-commit "
                "mark where this stops being ordinary upstream movement. Every repo generated from this "
                "snapshot ships that much stale template. Refresh it and review pin updates.",
                True,
            )
        return SnapshotDrift(
            f"{prefix}, {ahead} commit(s) newer. Refresh the snapshot and review pin updates.", False
        )
    if status == "behind":
        return SnapshotDrift(
            f"{prefix}, which is {behind} commit(s) OLDER than the snapshot. Upstream moved HEAD "
            "backwards -- refreshing to it would roll the snapshot back. Look before refreshing.",
            False,
        )
    return SnapshotDrift(f"{prefix}, on a diverged history. Review both before refreshing.", False)


def check_upstream_drift(source: TemplateSource) -> SnapshotDrift | None:
    """Compare one bundled snapshot with its upstream HEAD; None when they match.

    Raises RuntimeError when the upstream cannot be queried. Callers decide what
    "could not check" means to them: the audit reports it as an advisory, and
    snapshot_drift_issue.py must not read it as drift in either direction.
    """
    head = query_remote_head(source.repo)
    if head == source.revision:
        return None
    return describe_snapshot_drift(source, head)


def audit_upstream_drift(source: TemplateSource) -> tuple[list[str], list[str]]:
    """Return (failures, advisories) for one bundled template snapshot."""
    try:
        drift = check_upstream_drift(source)
    except RuntimeError as exc:
        # Being unable to check is not an inconsistency, and an unreachable
        # upstream must not fail the weekly job.
        return [], [f"Unable to query upstream template HEAD for {source.repo}: {exc}"]
    if drift is None:
        return [], []
    return ([drift.message], []) if drift.blocking else ([], [drift.message])


def describe_network_error(exc: BaseException) -> str:
    # URLError keeps the socket error in .reason and prints itself as
    # "<urlopen error ...>", which is noise in an advisory. Everything else
    # NETWORK_ERRORS covers says what happened in its own str().
    return str(exc.reason) if isinstance(exc, urllib.error.URLError) else str(exc)


def github_api_json(url: str) -> object:
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": "atomic-image-builder-maintenance-audit",
    }
    token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
    if token:
        headers["Authorization"] = f"Bearer {token}"
    request = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=NETWORK_TIMEOUT_SECONDS) as response:
            return json.load(response)
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise RuntimeError(f"Invalid JSON response from GitHub: {exc}") from exc
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace").strip()
        raise RuntimeError(detail or f"HTTP {exc.code}") from exc
    except NETWORK_ERRORS as exc:
        raise RuntimeError(describe_network_error(exc)) from exc


def query_latest_github_semver_tag(action: str) -> str | None:
    payload = github_api_json(f"https://api.github.com/repos/{action}/tags?per_page=100")
    if not isinstance(payload, list):
        raise RuntimeError(f"Unexpected tag payload for {action}")
    latest_tag: str | None = None
    latest_version: tuple[int, int, int] | None = None
    for item in payload:
        if not isinstance(item, dict):
            continue
        name = item.get("name")
        if not isinstance(name, str):
            continue
        version = parse_version_tag(name)
        if version is None:
            continue
        if latest_version is None or version > latest_version:
            latest_tag = name
            latest_version = version
    return latest_tag


def query_github_ref_sha(action: str, ref: str) -> str | None:
    payload = github_api_json(f"https://api.github.com/repos/{action}/commits/{ref}")
    if not isinstance(payload, dict):
        raise RuntimeError(f"Unexpected commit payload for {action}@{ref}")
    sha = payload.get("sha")
    return sha if isinstance(sha, str) else None


def iter_pinned_refs(
    actions: Mapping[str, tuple[str, str]] = ACTION_PINS,
    ref_pins: Mapping[str, tuple[str, str]] = ACTION_REF_PINS,
) -> list[tuple[str, str, str]]:
    # Both pin tables describe the same thing -- "this action, at this label,
    # is this SHA" -- so freshness can be checked over them together. The
    # ref-pin table is keyed by "action@ref" and holds several keys per pin
    # (the tag and the SHA spellings), so dedupe on (action, label).
    seen: set[tuple[str, str]] = set()
    pinned: list[tuple[str, str, str]] = []
    # actions is keyed by action name, so its entries are already distinct;
    # only the ref-pin table below can repeat a pair. The set is built here
    # for that loop to check against.
    for action, (sha, label) in actions.items():
        seen.add((action, label))
        pinned.append((action, label, sha))
    for key, (sha, label) in ref_pins.items():
        action = key.split("@", 1)[0]
        if (action, label) not in seen:
            seen.add((action, label))
            pinned.append((action, label, sha))
    return pinned


def query_github_comparison(action: str, base: str, head: str) -> tuple[str, int, int] | None:
    payload = github_api_json(f"https://api.github.com/repos/{action}/compare/{base}...{head}")
    if not isinstance(payload, dict):
        raise RuntimeError(f"Unexpected compare payload for {action}")
    status = payload.get("status")
    ahead = payload.get("ahead_by")
    behind = payload.get("behind_by")
    if not isinstance(status, str) or not isinstance(ahead, int) or not isinstance(behind, int):
        return None
    return status, ahead, behind


def describe_pin_drift(action: str, label: str, sha: str, head: str) -> str:
    # Direction matters more than the mismatch. ublue-os/remove-unwanted-software
    # is pinned 26 commits AHEAD of what its v8 tag now points at -- upstream
    # moved the tag backwards onto an older commit -- so "refresh this pin"
    # would have been a downgrade. Saying only "these differ" invites exactly
    # that mistake, so ask which way before wording the advisory.
    kind = "tag" if parse_version_tag(label) is not None else "branch"
    prefix = f"Action pin {action} no longer matches the {kind} it names: pinned {sha[:12]}, {label} is now {head[:12]}"
    try:
        comparison = query_github_comparison(action, sha, head)
    except RuntimeError:
        comparison = None
    if comparison is None:
        return f"{prefix}. Compare them before refreshing; {UNKNOWN_DIRECTION}."
    status, ahead, behind = comparison
    if status == "ahead":
        return f"{prefix}, {ahead} commit(s) newer. Repos generated from this pin ship the older action; refresh it."
    if status == "behind":
        return (
            f"{prefix}, which is {behind} commit(s) OLDER than the pin. Upstream moved the {kind} backwards -- "
            f"{REFRESH_WOULD_DOWNGRADE}. Leave the pin alone unless that is what you want."
        )
    return f"{prefix}, on a diverged history. Review both before refreshing."


def audit_action_pin_freshness(
    pinned: Sequence[tuple[str, str, str]] | None = None,
) -> list[str]:
    # A SHA pin carries a human label -- "v7", "main" -- and that label is a
    # claim about what the SHA is. This checks the claim: resolve the label
    # upstream and see whether it still points at the pinned commit.
    #
    # This catches what audit_action_update_availability() cannot. A pin
    # labelled v7 stays "current" against a v7.0.1 release by that function's
    # rules, because the label's precision says only a major bump counts --
    # but the pinned SHA is frozen at v7.0.0, so every repo generated from it
    # ships the older action and gets a Dependabot PR on day one. Same for a
    # branch label like "main", which that function skips entirely.
    #
    # Immutable exact tags (v4.6.0) resolve to themselves forever, so they
    # stay quiet here. Moving tags and branches are the ones that drift -- in
    # either direction, which is why describe_pin_drift() asks which way before
    # telling anyone to refresh.
    findings: list[str] = []
    for action, label, sha in iter_pinned_refs() if pinned is None else pinned:
        try:
            head = query_github_ref_sha(action, label)
        except RuntimeError as exc:
            findings.append(f"Unable to resolve {action}@{label} upstream: {exc}")
            continue
        if head is None or head == sha:
            continue
        findings.append(describe_pin_drift(action, label, sha, head))
    return findings


def audit_action_update_availability(
    actions: Mapping[str, tuple[str, str]] = ACTION_PINS,
) -> list[str]:
    findings: list[str] = []
    for action, (_sha, label) in actions.items():
        if parse_version_tag(label) is None:
            continue
        try:
            latest_tag = query_latest_github_semver_tag(action)
        except RuntimeError as exc:
            findings.append(f"Unable to query upstream tags for {action}: {exc}")
            continue
        if latest_tag is None:
            continue
        if not is_newer_version_available(label, latest_tag):
            continue
        findings.append(
            f"Action pin {action} is behind the latest upstream tag: current {label}, latest {latest_tag}. Review and refresh ACTION_PINS if appropriate."
        )
    return findings


def audit_shipped_pins(repo_root: Path = Path(__file__).resolve().parent) -> list[str]:
    """Every advisory about a pin that upstream has moved past.

    snapshot_drift_issue.py files the same list as a tracking issue, so a new
    pin check added here is both printed by the audit and tracked.
    """
    return [
        *audit_action_update_availability(),
        *audit_action_pin_freshness(),
        # The three image pins are registry reads, but they age the same way.
        *audit_brew_image_pin(),
        *audit_disk_builder_image_pin(),
        *audit_bluebuild_cli_image_pin(),
        # The cosign version is a release pin rather than a digest, but it
        # ages the same way and nothing else here would notice it (#737).
        *audit_cosign_release(),
        *audit_ci_tool_releases(repo_root),
    ]


def run_audit(
    repo_root: Path, *, skip_upstream: bool, check_action_updates: bool = False
) -> tuple[list[str], list[str]]:
    """Return (failures, advisories).

    Failures mean the repository is internally inconsistent -- a metadata file
    missing, an action not covered by the pin tables, a workflow SHA that
    disagrees with them, a pin table value that is not a SHA at all. They are
    the repo contradicting itself, they are fixable here, and the audit exits
    non-zero for them.

    Advisories mean something outside the repo moved: an action pin's tag or
    branch, or a bundled template snapshot's upstream. They are reported and do
    not fail the run. Nothing is wrong at the moment they appear, and they
    reappear every time upstream commits, so failing on them would leave the
    weekly audit permanently red -- which costs the failures above their only
    channel, since nobody re-reads a job that is red every week anyway.

    The one advisory that can graduate into a failure is snapshot drift, once
    it passes SNAPSHOT_DRIFT_FAILURE_COMMITS. Past that it is no longer
    upstream having moved this week; it is nobody having looked in months,
    while every generated repo ships the stale template. Red then means what
    red should mean, and it cannot recur weekly the way a flat comparison did.

    One network check reports a failure outright: the `aib` attached to the
    latest release not being the contrib/aib on this checkout. That is not
    upstream moving, it is this repository's own release trailing its own
    `main` while the docs describe the newer wrapper, and only a release
    cut here clears it -- see audit_wrapper_release().
    """
    findings = audit_local_snapshot(repo_root)
    advisories: list[str] = []
    if not skip_upstream:
        for source_rel, _workflow_rel in TEMPLATE_SOURCES:
            source_path = repo_root / source_rel
            try:
                source = load_template_source(source_path)
            except (OSError, ValueError):
                source = None
            if source is not None:
                # Usually an advisory. Both template upstreams are active, so
                # the pinned revision differs from their HEAD on almost any
                # given Monday; as a flat failure this took the weekly job red
                # on 5 of its last 6 scheduled runs, every one of them for this
                # alone and none by more than 4 commits. A job that is always
                # red cannot report the thing it exists to report -- a genuine
                # inconsistency from audit_local_snapshot() would have landed
                # in an already-failing run and gone unread. It still fails once
                # the drift is large enough to be neglect rather than movement.
                drift_findings, drift_advisories = audit_upstream_drift(source)
                findings.extend(drift_findings)
                advisories.extend(drift_advisories)
    if check_action_updates:
        advisories.extend(audit_shipped_pins(repo_root))
        # Same gate, and for the same reason: this is the run that is allowed
        # to go and ask upstream whether a pin has gone stale. The offline
        # callers (--skip-upstream, from nightly-compliance and ai-fix) get
        # the local checks only.
        advisories.extend(audit_container_trust_roots(repo_root))
        # Same gate, different bucket: the release asset trailing contrib/aib
        # is the repo contradicting itself, so it fails rather than advises.
        wrapper_findings, wrapper_advisories = audit_wrapper_release(repo_root)
        findings.extend(wrapper_findings)
        advisories.extend(wrapper_advisories)
    return findings, advisories


def iter_pinned_downloads(text: str) -> list[tuple[str, str, str]]:
    """(url, dest, digest) for every checksum-pinned download in a Containerfile.

    A download with no digest recorded against its destination is skipped
    rather than reported: whether one may exist at all is a question for
    tests/test_workflow_dependencies.py, which reads the same file offline.
    This function only answers "does what upstream serves still match what we
    wrote down".
    """
    joined = re.sub(r"\\\n\s*", " ", text)
    digests = {
        match.group("dest"): match.group("digest")
        for match in PINNED_DIGEST_RE.finditer(joined)
    }
    found: list[tuple[str, str, str]] = []
    for match in PINNED_DOWNLOAD_RE.finditer(joined):
        dest = match.group("dest").strip("\"'")
        digest = digests.get(dest)
        if digest is not None:
            found.append((match.group("url"), dest, digest))
    return found


def fetch_sha256(url: str) -> str:
    return hashlib.sha256(fetch_bytes(url)).hexdigest()


def audit_container_trust_roots(repo_root: Path) -> list[str]:
    """Advise when a pinned download no longer matches what upstream serves.

    The published image pins the two repository signing keys by sha256, which
    is what stops a repository's own host vouching for its own key. The cost
    of that pin is that a key rotated upstream stops the image building, and
    the first anyone would hear of it is a red nightly build with a checksum
    mismatch and no context.

    So it is checked here first, weekly, as an advisory carrying the digest to
    re-pin. Advisory rather than a failure because upstream rotating a key is
    a normal event that this repository does not control -- the same reasoning
    that keeps snapshot drift advisory -- and because nothing is wrong with the
    image already published: it was built against the key that was pinned when
    it was built.

    A digest that changed is never a rubber-stamp update. See
    maintenance_notes.txt, "Third-Party Repository Trust Roots", for
    confirming the fingerprint before writing the new value down.
    """
    path = repo_root / CONTAINERFILE
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        return [f"Unable to read {CONTAINERFILE}: {exc}"]
    advisories: list[str] = []
    for url, dest, digest in iter_pinned_downloads(text):
        try:
            actual = fetch_sha256(url)
        except RuntimeError as exc:
            advisories.append(f"Unable to check the pinned download {url}: {exc}")
            continue
        if actual != digest:
            advisories.append(
                f"{url} no longer matches the sha256 pinned for {dest} in "
                f"{CONTAINERFILE}: pinned {digest}, upstream {actual}. "
                "Confirm the key's fingerprint before re-pinning -- see "
                'maintenance_notes.txt, "Third-Party Repository Trust Roots".'
            )
    return advisories


def resolve_registry_tag_digest(registry: str, repository: str, tag: str) -> str:
    """Return the digest a registry currently serves for <repository>:<tag>.

    A HEAD on the manifest, repeated with a bearer token if the registry
    refuses the anonymous one. Registries disagree on whether a public
    repository needs a token to read at all: ghcr.io answers 401 and names
    its token endpoint in the WWW-Authenticate challenge, quay.io answers
    outright and keeps its endpoint somewhere else. Following the challenge
    is the one shape that works for both, and for the next registry a pin
    lands on, where assuming an endpoint would be right for exactly one.

    The digest comes from the response header rather than from hashing the
    body: a registry is entitled to re-serialize a manifest, and the header is
    the value it will honour in a `COPY --from=...@sha256:...`.
    """
    url = f"https://{registry}/v2/{repository}/manifests/{tag}"
    headers = {"Accept": OCI_MANIFEST_ACCEPT, "User-Agent": USER_AGENT}
    try:
        response_headers = head_registry_manifest(url, headers)
    except urllib.error.HTTPError as exc:
        if exc.code != 401:
            raise RuntimeError(f"HTTP {exc.code}") from exc
        token = fetch_registry_pull_token(exc.headers.get("WWW-Authenticate", ""), registry, repository)
        try:
            response_headers = head_registry_manifest(url, {**headers, "Authorization": f"Bearer {token}"})
        except urllib.error.HTTPError as retry_exc:
            raise RuntimeError(f"HTTP {retry_exc.code}") from retry_exc
        except NETWORK_ERRORS as retry_exc:
            raise RuntimeError(describe_network_error(retry_exc)) from retry_exc
    except NETWORK_ERRORS as exc:
        raise RuntimeError(describe_network_error(exc)) from exc
    digest = response_headers.get("Docker-Content-Digest")
    if not digest:
        raise RuntimeError(f"{registry} returned no Docker-Content-Digest for {repository}:{tag}")
    return digest


def head_registry_manifest(url: str, headers: Mapping[str, str]) -> Mapping[str, str]:
    # Lets urllib's own errors escape: the caller decides whether a 401 is a
    # failure or an invitation to fetch a token.
    request = urllib.request.Request(url, headers=dict(headers), method="HEAD")
    with urllib.request.urlopen(request, timeout=NETWORK_TIMEOUT_SECONDS) as response:
        return response.headers


def fetch_registry_pull_token(challenge: str, registry: str, repository: str) -> str:
    """Exchange a registry's Bearer challenge for the pull token it asks for.

    The realm is the token endpoint; service and scope are echoed back to it
    as query parameters, as the distribution spec's token flow has it. Either
    `token` or `access_token` is a valid spelling of the answer.
    """
    params = dict(BEARER_CHALLENGE_PARAM_RE.findall(challenge)) if challenge.startswith("Bearer ") else {}
    realm = params.pop("realm", None)
    if not realm:
        raise RuntimeError(f"{registry} refused an anonymous read of {repository} and offered no token endpoint")
    query = {key: value for key, value in params.items() if key in {"service", "scope"}}
    token_request = urllib.request.Request(
        f"{realm}?{urllib.parse.urlencode(query)}" if query else realm,
        headers={"User-Agent": USER_AGENT},
    )
    try:
        with urllib.request.urlopen(token_request, timeout=NETWORK_TIMEOUT_SECONDS) as response:
            payload = json.load(response)
    except urllib.error.HTTPError as exc:
        raise RuntimeError(f"HTTP {exc.code} requesting a pull token") from exc
    except (*NETWORK_ERRORS, ValueError) as exc:
        raise RuntimeError(describe_network_error(exc)) from exc
    token = None
    if isinstance(payload, dict):
        token = payload.get("token") or payload.get("access_token")
    if not isinstance(token, str) or not token:
        raise RuntimeError(f"{registry} issued no pull token for {repository}")
    return token


def audit_image_pin(*, repo: str, tag: str, digest: str, constant: str, review: str) -> list[str]:
    """Advise when a pinned image's tag no longer resolves to its pin.

    Advisory, not a failure, for the same reason snapshot drift is: upstream
    publishing a new image is a normal event this repository does not
    control, and nothing is wrong with what is pinned at the moment it
    happens. `review` says what re-pinning has to check, because for both
    pins it is a review rather than a bump.
    """
    registry, _, repository = repo.partition("/")
    reference = f"{repo}:{tag}"
    try:
        upstream = resolve_registry_tag_digest(registry, repository, tag)
    except RuntimeError as exc:
        return [f"Unable to resolve {reference} upstream: {exc}"]
    if upstream == digest:
        return []
    return [
        f"{reference} no longer resolves to the digest pinned in {constant}: "
        f"pinned {digest}, upstream {upstream}. {review}"
    ]


def audit_brew_image_pin() -> list[str]:
    """Advise when the Homebrew payload tag no longer resolves to the pin.

    The payload is copied whole into `/` of every generated image that enables
    Homebrew, which is why it is pinned by digest rather than by tag. The cost
    of that pin is the one every pin has: upstream moves and the pinned copy
    quietly ages, and without a check the first sign of it would be a user
    reporting that a generated image ships a Homebrew months older than the
    one they installed by hand.

    Re-pinning is a review, not a bump -- a new payload can add files that the
    two payload test modules do not know about, and neither the login-fragment
    strip nor the brew-setup drop-in covers what it has not seen.
    """
    return audit_image_pin(
        repo=UNIVERSAL_BLUE_BREW_IMAGE_REPO,
        tag=UNIVERSAL_BLUE_BREW_IMAGE_TAG,
        digest=UNIVERSAL_BLUE_BREW_IMAGE_DIGEST,
        constant="UNIVERSAL_BLUE_BREW_IMAGE_DIGEST",
        review=(
            "Review what the new payload ships before re-pinning -- "
            "tests/test_brew_login_fragments.py and tests/test_brew_setup_staging.py "
            "reproduce the files the pinned one carries."
        ),
    )


def audit_disk_builder_image_pin() -> list[str]:
    """Advise when the bootc-image-builder tag no longer resolves to the pin.

    The builder produces every qcow2 and installer ISO a generated repository
    publishes, from its workflow and from `just build-qcow2` alike. Its pin
    ages differently from the payload's: what a stale builder costs is not
    an old Homebrew but a builder that has fallen behind the bootc in the
    base images the wizard offers, so the review a re-pin needs is a
    compatibility one.
    """
    return audit_image_pin(
        repo=BOOTC_IMAGE_BUILDER_IMAGE_REPO,
        tag=BOOTC_IMAGE_BUILDER_IMAGE_TAG,
        digest=BOOTC_IMAGE_BUILDER_IMAGE_DIGEST,
        constant="BOOTC_IMAGE_BUILDER_IMAGE_DIGEST",
        review=(
            "Confirm the new builder still handles the base images the wizard "
            "offers before re-pinning -- a disk build against each is the check."
        ),
    )


def audit_bluebuild_cli_image_pin() -> list[str]:
    """Advise when the BlueBuild CLI installer tag no longer resolves to the pin.

    The CLI is copied out of this image and run on the host, as the user, to
    render a recipe for a local test build; that is why it is pinned by
    digest. Its pin ages into a parity gap rather than a stale payload: CI
    installs the tag, so a moved tag means local builds render with a CLI a
    step behind the one CI uses, and the review a re-pin needs is that the
    wizard's recipe still renders with the new one.
    """
    return audit_image_pin(
        repo=BLUEBUILD_CLI_INSTALLER_IMAGE_REPO,
        tag=BLUEBUILD_CLI_INSTALLER_IMAGE_TAG,
        digest=BLUEBUILD_CLI_INSTALLER_IMAGE_DIGEST,
        constant="BLUEBUILD_CLI_INSTALLER_IMAGE_DIGEST",
        review=(
            "CI installs this tag, so local BlueBuild test builds now render with "
            "an older CLI than CI's; confirm a local build of the wizard's recipe "
            "still renders with the new one before re-pinning."
        ),
    )


COSIGN_RELEASE_REPO = "sigstore/cosign"
COSIGN_PIN_SITES = (
    "Containerfile (the cosign RPM URL and its sha256)",
    ".github/workflows/publish-image.yml (cosign-release)",
    "atomic_image_builder.py (COSIGN_COMPATIBILITY_FLOOR)",
    "template_snapshots/containerfile/.github/workflows/build.yml (cosign-release)",
)


def audit_cosign_release() -> list[str]:
    """Advise when sigstore/cosign has released past the pinned version.

    One cosign version is written into four places: the tool image's own RPM
    download, the workflow that signs that image, COSIGN_COMPATIBILITY_FLOOR,
    and the containerfile template a new repository starts from. Every other
    pin the repository carries had a weekly check for upstream movement and
    this one did not, so cosign 3.1.3 -- a security release -- went unreported
    for two months (#737). Renovate here only reads Dockerfile FROM lines
    and Dependabot is not configured, so neither catches it.

    Advisory, like the image pins: upstream releasing is not something wrong
    here. Bumping is the maintainer's call, because raising the floor also
    rewrites generated repositories' workflows. The latest *release* is asked
    for rather than the newest tag, so tags never published as releases are
    skipped.
    """
    try:
        latest, _assets = query_latest_release(COSIGN_RELEASE_REPO)
    except RuntimeError as exc:
        return [f"Unable to query the latest release of {COSIGN_RELEASE_REPO}: {exc}"]
    if not is_newer_version_available(COSIGN_COMPATIBILITY_FLOOR, latest):
        return []
    return [
        f"{COSIGN_RELEASE_REPO} has released {latest}; the pinned cosign is "
        f"{COSIGN_COMPATIBILITY_FLOOR}. A bump updates all four sites together: "
        + "; ".join(COSIGN_PIN_SITES)
        + ". The Containerfile sha256 must be re-pinned with the new RPM URL, and "
        "raising COSIGN_COMPATIBILITY_FLOOR rewrites generated repositories' workflows, "
        "so review the release notes before bumping."
    ]


def iter_ci_tool_pins(repo_root: Path) -> dict[tuple[str, str, str], list[str]]:
    """{(source, name, version): [workflow file, ...]} for every pinned CI tool.

    Only this repository's own workflows are read. The bundled snapshots are
    upstream's files, and their drift has a check of its own.
    """
    pins: dict[tuple[str, str, str], list[str]] = {}
    directory = repo_root / WORKFLOW_DIRS[0]
    for path in sorted([*directory.glob("*.yml"), *directory.glob("*.yaml")]):
        for line in path.read_text().splitlines():
            if line.lstrip().startswith("#"):
                continue
            found = [("github", match) for match in RELEASE_DOWNLOAD_RE.finditer(line)]
            if "pip install" in line:
                found.extend(("pypi", match) for match in PIP_PIN_RE.finditer(line))
            found.extend(("rubygems", match) for match in GEM_PIN_RE.finditer(line))
            for source, match in found:
                files = pins.setdefault((source, match.group("name"), match.group("version")), [])
                if path.name not in files:
                    files.append(path.name)
    return pins


def workflow_pythons(repo_root: Path, files: Sequence[str]) -> set[tuple[int, int]]:
    """The Python versions the named workflows set up."""
    pythons: set[tuple[int, int]] = set()
    for name in files:
        for line in (repo_root / WORKFLOW_DIRS[0] / name).read_text().splitlines():
            match = SETUP_PYTHON_RE.match(line)
            if match:
                pythons.add((int(match.group(1)), int(match.group(2))))
    return pythons


def python_satisfies(python: tuple[int, int], requires_python: str) -> bool:
    """Whether a Requires-Python specifier admits this minor version.

    setup-python installs the newest patch of a minor version, so the patch is
    taken to be higher than any a specifier names. A clause that cannot be read
    is ignored, as pip ignores it.
    """
    version = (*python, 999)
    for clause in requires_python.split(","):
        match = REQUIRES_CLAUSE_RE.fullmatch(clause)
        if match is None:
            continue
        operator, text, wildcard = match.groups()
        bound = tuple(int(part) for part in text.split("."))
        # A shorter bound needs no zeros added: the patch above is higher anyway.
        if operator in ("==", "!="):
            equal = version[: len(bound)] == bound if wildcard else version == bound
            allowed = equal == (operator == "==")
        elif operator == "~=":
            allowed = version >= bound and version[: len(bound) - 1] == bound[:-1]
        else:
            allowed = {
                ">=": version >= bound,
                "<=": version <= bound,
                ">": version > bound,
                "<": version < bound,
            }[operator]
        if not allowed:
            return False
    return True


def newest_installable_release(payload: object, pythons: set[tuple[int, int]]) -> str | None:
    """The highest final PyPI release pip can install on every given Python.

    `info.version` is the newest release whatever it requires, so advising it
    can name one that the workflows cannot install.
    """
    releases = payload.get("releases") if isinstance(payload, dict) else None
    if not isinstance(releases, dict):
        return None
    installable = [
        version
        for version, files in releases.items()
        if FINAL_VERSION_RE.fullmatch(version)
        and isinstance(files, list)
        and any(
            isinstance(file, dict)
            and not file.get("yanked")
            and all(python_satisfies(python, file.get("requires_python") or "") for python in pythons)
            for file in files
        )
    ]
    return max(installable, key=lambda version: tuple(int(part) for part in version.split(".")), default=None)


def query_latest_tool_version(source: str, name: str, pythons: set[tuple[int, int]] | None = None) -> str:
    if source == "github":
        return query_latest_release(name)[0]
    if source == "pypi":
        url = f"https://pypi.org/pypi/{name}/json"
    else:
        url = f"https://rubygems.org/api/v1/versions/{name}/latest.json"
    try:
        payload = json.loads(fetch_bytes(url))
    except ValueError as exc:
        raise RuntimeError(f"Invalid JSON response from {url}: {exc}") from exc
    if source == "pypi":
        version = newest_installable_release(payload, pythons or set())
    else:
        version = payload.get("version") if isinstance(payload, dict) else None
    if not isinstance(version, str) or not version:
        raise RuntimeError(f"Unexpected version payload from {url}")
    return version


def audit_ci_tool_releases(repo_root: Path) -> list[str]:
    """Advise when a tool CI installs at a fixed version has a newer release.

    These versions are typed into the workflows by hand. Renovate here only
    reads Dockerfile FROM lines and Dependabot is not configured, so nothing
    else says when one falls behind. The version is read from the workflow, so
    a tool added there is checked without being listed here.
    """
    advisories: list[str] = []
    for (source, name, version), files in sorted(iter_ci_tool_pins(repo_root).items()):
        try:
            latest = query_latest_tool_version(source, name, workflow_pythons(repo_root, files))
        except RuntimeError as exc:
            advisories.append(f"Unable to query the latest release of {name}: {exc}")
            continue
        # just, PyPI and RubyGems write versions without the "v".
        if is_newer_version_available(f"v{version.removeprefix('v')}", f"v{latest.removeprefix('v')}"):
            advisories.append(
                f"CI tool {name} has released {latest}; the pinned version is {version}, in "
                f"{', '.join(files)}. Move every file together, with the sha256 where one is recorded."
            )
    return advisories


def query_latest_release(repo: str) -> tuple[str, dict[str, str]]:
    """Return (tag, {asset name: download URL}) for a repository's latest release.

    The API's `latest` is the release `releases/latest/download/<asset>` --
    the URL in the install docs -- redirects to: the newest published release
    that is neither a draft nor a prerelease. Asking the API rather than
    following that redirect is what puts the tag in the finding, so it can be
    acted on without a browser.
    """
    payload = github_api_json(f"https://api.github.com/repos/{repo}/releases/latest")
    if not isinstance(payload, dict):
        raise RuntimeError(f"Unexpected release payload for {repo}")
    tag = payload.get("tag_name")
    assets = payload.get("assets")
    if not isinstance(tag, str) or not tag or not isinstance(assets, list):
        raise RuntimeError(f"Unexpected release payload for {repo}")
    urls: dict[str, str] = {}
    for asset in assets:
        if not isinstance(asset, dict):
            continue
        name = asset.get("name")
        url = asset.get("browser_download_url")
        if isinstance(name, str) and isinstance(url, str):
            urls[name] = url
    return tag, urls


def audit_wrapper_release(repo_root: Path) -> tuple[list[str], list[str]]:
    """Return (failures, advisories) for the wrapper the latest release serves.

    The recommended install downloads `aib` from the latest release and checks
    it against the `aib.sha256` published beside it. That check proves the
    download is the file the release carries; nothing proved the release
    carries the file `main` describes. It did not (#356): the install path
    moved to the release URL without a release being cut, so for weeks the
    docs described a wrapper that verifies the image and withholds the token
    from an unverified one, while every user following them installed the
    v0.9.5 wrapper, which does neither.

    A failure, not an advisory, when the digests differ. The other network
    checks advise because something outside this repository moved and nothing
    is wrong at the moment they fire. Here nothing outside moved: this is the
    repository's own release trailing its own `main`, every new install is
    affected for as long as it lasts, and the one thing that clears it -- a
    release -- is cut here. It cannot recur weekly on its own either, only
    after a change to contrib/aib that nobody released, which is the neglect
    a red audit exists to report. Being unable to check stays an advisory,
    as everywhere else: blocking on a rate limit is how a rate limit becomes
    a red audit.

    A release the install cannot complete from is also a failure: no `aib`
    asset, no `aib.sha256` beside it, or a checksum with any line that does
    not name the `aib` it sits beside with the digest of it. The install docs
    fetch both by name and pipe the second into `sha256sum -c`, which checks
    every line and fails if any one does, so any of those is a recommended
    install that stops with a 404, a missing file or a checksum mismatch, and
    a green audit over it would be reporting on a wrapper nobody can install.
    Which repair the finding names depends on the tag: publish-wrapper.yml's
    dispatch packages the tag's own contrib/aib, so it repairs the release
    only while that is still the wrapper on this checkout; otherwise the
    dispatch would attach an outdated wrapper and the next audit would trade
    this finding for the digest mismatch above, and a release is the fix.
    """
    source = repo_root / WRAPPER_SOURCE
    try:
        expected = hashlib.sha256(source.read_bytes()).hexdigest()
    except OSError as exc:
        return [], [f"Unable to read {WRAPPER_SOURCE}: {exc}"]
    try:
        tag, assets = query_latest_release(WRAPPER_RELEASE_REPO)
    except RuntimeError as exc:
        return [], [f"Unable to query the latest release of {WRAPPER_RELEASE_REPO}: {exc}"]
    missing = [name for name in (WRAPPER_ASSET, WRAPPER_CHECKSUM_ASSET) if name not in assets]
    if missing:
        names = " or ".join(f"`{name}`" for name in missing)
        return [
            f"Release {tag} of {WRAPPER_RELEASE_REPO} carries no {names} asset, so the recommended "
            f"wrapper install in README.md fails. {describe_wrapper_release_repair(tag, expected)}"
        ], []
    try:
        published = hashlib.sha256(fetch_bytes(assets[WRAPPER_ASSET])).hexdigest()
        checksum = fetch_bytes(assets[WRAPPER_CHECKSUM_ASSET]).decode("utf-8", errors="replace")
    except RuntimeError as exc:
        return [], [f"Unable to download the `{WRAPPER_ASSET}` release assets: {exc}"]
    recorded, others = parse_wrapper_checksum(checksum)
    if not recorded:
        return [
            f"The `{WRAPPER_CHECKSUM_ASSET}` attached to release {tag} does not record a sha256 for a "
            f"file named `{WRAPPER_ASSET}`, so the recommended install's `sha256sum -c` fails. "
            f"{describe_wrapper_release_repair(tag, expected)}"
        ], []
    if others:
        names = ", ".join(f"`{name}`" for name in others)
        return [
            f"The `{WRAPPER_CHECKSUM_ASSET}` attached to release {tag} also lists {names}, which the "
            f"recommended install does not download, so its `sha256sum -c` fails on the missing file. "
            f"{describe_wrapper_release_repair(tag, expected)}"
        ], []
    stale = next((digest for digest in recorded if digest != published), None)
    if stale is not None:
        return [
            f"The `{WRAPPER_CHECKSUM_ASSET}` attached to release {tag} records {stale}, but the "
            f"`{WRAPPER_ASSET}` beside it hashes to {published}, so the recommended install's "
            f"`sha256sum -c` fails. {describe_wrapper_release_repair(tag, expected)}"
        ], []
    if published == expected:
        return [], []
    return [
        f"The `{WRAPPER_ASSET}` attached to release {tag} is not the {WRAPPER_SOURCE} on this "
        f"checkout: release sha256 {published}, checkout {expected}. The recommended install "
        "serves the release, so new users are running a wrapper the docs no longer describe. "
        'Cut a release -- maintainer_docs/MAINTAINER.md, "Cutting a release".'
    ], []


def fetch_bytes(url: str) -> bytes:
    # The one download helper: fetch_sha256() hashes what this returns. Two
    # copies had drifted -- this one kept a literal timeout and caught
    # URLError only, so a stalled release-asset read escaped
    # audit_wrapper_release() as a traceback, the #350 failure (#489).
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(request, timeout=NETWORK_TIMEOUT_SECONDS) as response:
            return response.read()
    except urllib.error.HTTPError as exc:
        raise RuntimeError(f"HTTP {exc.code}") from exc
    except NETWORK_ERRORS as exc:
        raise RuntimeError(describe_network_error(exc)) from exc


def parse_wrapper_checksum(text: str) -> tuple[list[str], list[str]]:
    """Return (digests recorded for `aib`, other names listed) in a checksum.

    The install saves the download under the asset's own name and runs the
    checksum file through `sha256sum -c`, which looks up each line's file by
    the name on that line and fails if any line fails. A line for any other
    name -- `contrib/aib`, say, from a checksum written outside
    publish-wrapper.yml -- is a file that does not exist, and the check fails
    even beside a correct `aib` line (#531); so does a second `aib` line with
    another digest. Every line is returned for the caller to judge, not just
    the first `aib` one. A line that is not a checksum line is skipped, as
    `sha256sum -c` skips it without `--strict`.
    """
    recorded: list[str] = []
    others: list[str] = []
    for line in text.splitlines():
        match = WRAPPER_CHECKSUM_LINE_RE.match(line.strip())
        if not match:
            continue
        if match.group("name") == WRAPPER_ASSET:
            recorded.append(match.group("digest"))
        else:
            others.append(match.group("name"))
    return recorded, others


def describe_wrapper_release_repair(tag: str, expected: str) -> str:
    """Say what repairs a release the wrapper install cannot complete from.

    publish-wrapper.yml's dispatch checks out the tag it is given and attaches
    that tag's contrib/aib, so it is the repair only while the tag's wrapper
    is still the one on this checkout. When `main` has moved on, the dispatch
    would attach an outdated wrapper, and the next audit would swap this
    finding for the digest mismatch -- a release is the only thing that
    clears both. When the tag's wrapper cannot be fetched, the release is
    the repair that cannot be wrong.
    """
    url = f"https://raw.githubusercontent.com/{WRAPPER_RELEASE_REPO}/{tag}/{WRAPPER_SOURCE.as_posix()}"
    try:
        tagged = hashlib.sha256(fetch_bytes(url)).hexdigest()
    except RuntimeError as exc:
        return (
            f"Unable to download {url} to tell whether the tag's {WRAPPER_SOURCE} is this "
            f"checkout's ({exc}). Cut a release -- maintainer_docs/MAINTAINER.md, "
            '"Cutting a release"; a `publish-wrapper.yml` dispatch on the tag would attach '
            "whatever wrapper the tag has."
        )
    if tagged == expected:
        return (
            f"Run `gh workflow run publish-wrapper.yml -f tag={tag}`, which attaches the tag's "
            f"{WRAPPER_SOURCE} and a checksum written from it."
        )
    return (
        f"The {WRAPPER_SOURCE} at tag {tag} (sha256 {tagged}) is not this checkout's ({expected}) "
        "either, so a `publish-wrapper.yml` dispatch on the tag would attach an outdated wrapper. "
        'Cut a release -- maintainer_docs/MAINTAINER.md, "Cutting a release".'
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Audit bundled template snapshot drift and workflow action pin coverage.")
    parser.add_argument(
        "--repo-root",
        type=Path,
        default=Path(__file__).resolve().parent,
        help="Path to the repository root.",
    )
    parser.add_argument(
        "--skip-upstream",
        action="store_true",
        help="Run only local consistency checks without querying the upstream template HEAD.",
    )
    parser.add_argument(
        "--check-action-updates",
        action="store_true",
        help=(
            "Also query upstream and report action pins that trail newer semver tags or no "
            "longer match the tag or branch they name. Reported as advisories, not failures. "
            "Also fails if the `aib` attached to the latest release is not contrib/aib."
        ),
    )
    args = parser.parse_args(argv)

    findings, advisories = run_audit(
        args.repo_root.resolve(),
        skip_upstream=args.skip_upstream,
        check_action_updates=args.check_action_updates,
    )
    if advisories:
        print("Action pin advisories (not failures):")
        for advisory in advisories:
            print(f"- {advisory}")
        print()

    if not findings:
        print("Maintenance audit passed.")
        return 0

    print("Maintenance audit failed:")
    for finding in findings:
        print(f"- {finding}")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
