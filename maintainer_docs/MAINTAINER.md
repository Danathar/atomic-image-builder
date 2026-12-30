# Maintainer Guide

What to do, and what to watch out for, when maintaining Atomic Image Builder.
End-user docs are in [docs/installing.md](../docs/installing.md) and [docs/using.md](../docs/using.md); development workflows are in
[CONTRIBUTING.md](../CONTRIBUTING.md).

---

## Cutting a release

Four steps, all of them yours. Everything after the tag is automated, apart
from merging the formula pull request and recording the release in
`ROADMAP.md`, both described at the end.

**A change to `contrib/aib` needs one.** The recommended install fetches the
wrapper from the latest release, not from `main`, so a wrapper fix merged
without a release reaches nobody who follows the docs — and the docs on `main`
describe a wrapper users do not have. That happened once (#356): the wrapper
gained its signature check and stopped forwarding the token to an unverified
image, the install moved to the release URL, and no release followed, so for
weeks every new install was the v0.9.5 wrapper, which did neither. The weekly
audit now fails when the released `aib` is not `contrib/aib` (see
[Reading the weekly audit](#reading-the-weekly-audit)); cutting the release is
what clears it.

**1. Branch from a current `main`.**

```bash
git fetch origin
git switch -c release/v0.9.1 --no-track origin/main
```

Naming `origin/main` as the base means it does not matter what you had checked
out or how far behind your local `main` was. That matters here: merging on
GitHub leaves the local copy behind, and branching from a stale one puts
unrelated reversions in the pull request.

`--no-track` stops the release branch adopting `main` as its upstream, which
would make a stray `git pull` merge `main` into it.

**2. Bump the version.** One line, in `atomic_image_builder.py`:

```python
VERSION = "0.9.1"
```

For a patch release that is the only file to edit. A new minor series (0.10
to 0.11) also changes the series named in three places, and `test` fails until
they match: the README's beta warning, the "Current state" line in
`ROADMAP.md`, and the version placeholder in
`.github/ISSUE_TEMPLATE/bug_report.yml`. Everything else derives from the
constant:

| Consumer                                         | How                                                                          |
| ------------------------------------------------ | ---------------------------------------------------------------------------- |
| `aib-tool --version` and the TUI banner          | reads the constant                                                           |
| Published image's version tag                    | `publish-image.yml` runs `--version` and takes field 2                       |
| Homebrew formula                                 | `homebrew_formula.py` imports `VERSION` and compares it to the formula's tag |
| `tool_version` in each managed repo's state file | written on create and update                                                 |

**3. Commit, push, and merge it.**

```bash
git commit -am "Bump VERSION to 0.9.1"
git push -u origin release/v0.9.1
gh pr create --fill
```

Merge once CI is green, then bring your local `main` up to date again:

```bash
git switch main && git pull
```

`main` is protected by a ruleset, so a direct push is refused: the bump has to
go through a pull request, and it cannot merge until `test` passes on it.

**4. Tag and publish.**

```bash
gh release create v0.9.1 --target main --title v0.9.1 --notes "..."
```

The tag carries a `v`; `VERSION` does not. `--target main` matters: the tag has
to point at a commit that already carries the new `VERSION`, which is why the
merge comes first.

**Then watch the automation.**

```bash
gh run watch "$(gh run list --workflow update-homebrew-formula.yml --limit 1 \
  --json databaseId --jq '.[0].databaseId')"
```

It checks out `main`, points the formula at the release, verifies the digest,
and pushes the change to a `formula/<tag>` branch. It does not open the pull
request: one opened with the workflow's own token would get no CI. Instead,
the run summary and a reminder issue titled *Open the Homebrew formula PR for
<tag>* both carry a link. Open it, click **Create pull request** (the title is
filled in), and merge the pull request once `test` passes. Then close the
reminder issue. If the summary says the branch was replaced and the pull
request was already open, close and reopen it so `test` runs on the new
commit. A newer release deletes an older release's formula branch and closes
its reminder.

To confirm after the merge, switch back to `main` first — the formula changed
there, not on your release branch:

```bash
git switch main && git pull
python3 homebrew_formula.py --check
```

It should print `Homebrew formula pin is current.`

**Then record the release against the beta-exit bar.** While the project is in
beta, add a row for the new tag to the
[Beta-exit progress](../ROADMAP.md#beta-exit-progress) table in `ROADMAP.md`
and update the count above it. That table is the only place the bar is checked
release by release, so a release left out of it is one nobody checked.
`tests/test_roadmap_doc.py` checks the row against `VERSION` and the coverage
gate.

### Order matters

The formula records a release tarball **and its sha256**, and a sha256 is a
fact about a published tag — it cannot be recorded before the tag exists. That
is why the formula update comes last, after the release, rather than riding
along with the version bump.

Tagging without bumping first is caught, not silently shipped:
`publish-image.yml` refuses a tag that does not name the commit's `VERSION`,
and the formula workflow's `--check` compares the formula's tag against
`VERSION` on `main` and fails. Do not bump and then dispatch either one again.
The tag still points at the commit without the bump, so the formula would pass
the check and Homebrew would install the old version under the new number.
Delete the release together with its tag, then start again at step 1:

```bash
gh release delete v0.9.1 --cleanup-tag
```

The tag has to go too: `gh release create` ignores `--target` when the tag
already exists.

### How Homebrew users actually get the new version

In the normal case they just run `brew update && brew upgrade` and it works,
because the automation has already updated the formula. Nothing else is needed.

What is worth understanding is *why*, because it explains the one failure mode.
**Homebrew only ever reads the formula file. It has no knowledge of your
releases at all.** `brew update` git-pulls the tap; `brew upgrade` compares
what is installed against the version parsed out of the formula's `url`:

```
url              .../archive/refs/tags/v0.9.0.tar.gz
formula version  0.9.0
installed        0.9.0
outdated         False
```

Nothing in that chain polls GitHub for releases. So if a release is tagged and
the formula is never updated, brew reports `outdated: False` **indefinitely** —
users do not catch up later, because there is nothing to catch up to. That is
why the formula update is automated, and why the weekly audit re-checks it
independently rather than trusting the automation ran.

---

## Distribution channels

Three, with deliberately different freshness contracts. When someone reports a
bug, ask which one they used.

| Channel           | Command                     | Tracks                  | Updates when               |
| ----------------- | --------------------------- | ----------------------- | -------------------------- |
| Container wrapper | `aib`                       | `main`                  | Every run — `--pull=newer` |
| Homebrew          | `aib-tool`                  | Tagged releases         | `brew upgrade`             |
| Source checkout   | `./atomic_image_builder.py` | Whatever is checked out | `git pull`                 |

The container is always the freshest. Homebrew is deliberately behind, moving
only when you cut a release.

The first row is about the *image* the wrapper runs. The wrapper script itself
is the opposite: the recommended install takes it from the latest release, so
`contrib/aib` reaches users only when you cut one — see [Cutting a
release](#cutting-a-release).

---

## What runs automatically

| Workflow                      | Fires on                               | Does                                                                                                                                                                                                                                         |
| ----------------------------- | -------------------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `ci.yml`                      | push, PR, dispatch                     | Tests (on the oldest supported Python and newer ones), coverage gate at 90%, ruff, shellcheck, actionlint, hadolint; builds the image and collects e2e coverage when image files change                                                      |
| `publish-image.yml`           | push to `main`, release, dispatch      | Builds and pushes to GHCR                                                                                                                                                                                                                    |
| `update-homebrew-formula.yml` | release published, dispatch            | Points the formula at the release on a `formula/<tag>` branch and opens an issue with the link that opens its pull request                                                                                                                   |
| `publish-wrapper.yml`         | release published, dispatch            | Attaches `contrib/aib` and its sha256 to the release, which is what the recommended wrapper install downloads and verifies                                                                                                                   |
| `maintenance-audit.yml`       | Mondays 06:00 UTC, dispatch            | Snapshot drift and stale pins (a tracking issue each), action pin coverage, pin freshness, formula pin, released wrapper vs `contrib/aib`                                                                                                    |
| `nightly-compliance.yml`      | Daily 04:17 UTC, dispatch              | Rebuilds `main`'s image from scratch and re-runs the gate against it (a failure means something outside the repo moved); separately checks other repositories' copies of the shared safety files                                             |
| `triage.yml`                  | Issue opened, dispatch                 | Adds an `acmm-lN` label by title, and `security` when the text names cosign, a signing key, gh_token, a credential, or prompt injection. Additive only; never removes a label                                                                |
| `ai-fix.yml`                  | `ai-fix-requested` label, dispatch     | Posts the current gate result on the issue as context. Read-only: no code writes, no pull request, no model                                                                                                                                  |
| `agent-audit.yml`             | Monthly on the 1st 05:23 UTC, dispatch | Lists every agent pull request merged in the window with its backend and model, who merged it, and any Tier 4 path it touched; fails when one lacks its `-- hive:` (or older `— hive:`) signature line or a Signed-off-by trailer. Read-only |
| `agent-signature.yml`         | PR opened, edited, reopened or synced  | On a pull request the Hive app opened, fails when the description has no `-- hive:` (or older `— hive:`) signature line, using `agent-audit.yml`'s own test. Advisory: not a required check. Read-only                                       |
| `auto-issues.yml`             | A scheduled audit run finishes         | Opens an issue when a scheduled or dispatched run of `nightly-compliance.yml`, `maintenance-audit.yml` or `agent-audit.yml` fails on `main` (a cancelled scheduled run counts), comments on each further failure, closes it on a pass        |
| `variant-boot-test.yml`       | Daily 02:41 UTC, dispatch              | Generates a project for two bases from `BASE_IMAGES` (all of them each week), builds it with podman and boots it with bcvk; keeps one issue per failing base, closed when that base passes again                                             |

Only a build of `main` tags the image `latest` — a release published from an
older commit must not drag `latest` backwards. Only a release (a tag ref)
writes the version tag, so `:X.Y.Z` keeps naming the release after later
merges. Each ref has a concurrency group of its own, so a release build
waiting behind a merge cannot be cancelled by the next merge; merges to `main`
share one group and settle on the newest commit.

Both tags move only after the new image is signed. When the signing fails, the
run is red and the tags stay where they were, so users keep getting the last
signed image until the next merge publishes again.

Expect a release to produce **two** image publishes: one from the release, one
from merging the formula pull request into `main`. Same content, harmless.

When one of these goes red, or a scheduled one stops appearing at all,
[docs/ai-ops-runbook.md](../docs/ai-ops-runbook.md) says what it means and
what to do first.

---

## Reading the weekly audit

It distinguishes **failures** from **advisories**, and the difference matters.

**Failures** (exit 1) mean the repo is internally inconsistent: a snapshot
action not covered by the pin tables, a SHA that disagrees with them, a
missing or malformed `.template-source`, a released `aib` that is not the
`contrib/aib` on `main`. The repo is contradicting itself and it is fixable
here. Fix these.

**Advisories** do not fail the run. They mean something *outside* the repo
moved — an action pin's tag or branch, or a bundled template snapshot's
upstream. Nothing is wrong at the moment one appears, and it reappears every
time upstream commits, so failing on it would leave the audit permanently red
and train everyone to ignore it — which costs the failures above their only
channel.

Template snapshot drift used to be a flat failure and is now graduated (#129).
It had taken the weekly job red on 5 of its last 6 scheduled runs, every one
for that reason alone and none by more than 4 commits, with a manual refresh
pushed hours later. A job that is red every Monday cannot tell you about the
Monday something is actually wrong.

### Advisory → failure: the bundled template snapshot trails upstream

Both template upstreams are active, so ordinary drift is an advisory and says
how far behind you are:

```
Bundled template snapshot trails upstream HEAD: pinned b9783f6a1e2d,
upstream d95b282bd679, 4 commit(s) newer. Refresh the snapshot and review
pin updates.
```

Read the count, not just the presence, and refresh on your own schedule
rather than the cron's.

**Past `SNAPSHOT_DRIFT_FAILURE_COMMITS` (25) it fails the job again**, because
at that point it is not upstream having moved this week, it is nobody having
looked in months while every generated repo ships that much stale template.
Change the constant in `maintenance_audit.py` if that is the wrong line.

Three cases never block, whatever the distance, because each one would have
the audit demand a refresh it cannot say is correct:

| Message                               | Why it stays advisory                                                                                                                              |
| ------------------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------- |
| `N commit(s) OLDER than the snapshot` | Upstream was force-pushed backwards; refreshing rolls the snapshot back                                                                            |
| `on a diverged history`               | Needs both sides reviewed, not a blind refresh                                                                                                     |
| no count at all                       | The compare API was unavailable — rate limit, rewritten history, non-GitHub remote. Blocking on an unknown is how a rate limit becomes a red audit |

Sub-threshold drift also opens a **tracking issue**, titled *Bundled template
snapshot trails upstream*, because otherwise a green run's advisory reaches
only the job summary and nobody opens that. One issue, reused: the audit edits
it in place each week, leaves it untouched when nothing changed, and closes it
once the snapshots match upstream. Do not edit the body by hand — the next run
overwrites it. Closing it by hand is fine; it reopens as a new issue next week
if the drift is still there.

`snapshot_drift_issue.py` does that, and the audit job carries `issues: write`
for it. It exits 0 whatever GitHub does, so a rate limit or an auth blip
cannot turn a green audit red — which would recreate the problem #129 was
filed about.

A run that could not compare every snapshot — an upstream `git ls-remote`
failed, or a `.template-source` would not load — leaves the issue exactly as
it is: it does not open one, rewrite the body, or close it. Being unable to
check is neither drift nor proof that the drift cleared, and the next run that
can compare both snapshots decides. The audit itself still reports the failure
as an advisory (or, for unloadable metadata, a failure) in the job summary.

The same script keeps a second issue, *Pinned actions and images trail
upstream*, by the same rules. It lists every action, image, cosign and CI tool
pin the audit advises refreshing, because those advisories went unread too: every audit
run from early October to late December 2026 named the Homebrew image pin, and
it was not moved. A pin whose tag moved backwards is left out, since the advice
there is to do nothing.

### Advisory: a pin no longer matches its tag or branch

Read the **direction** before acting. The message states it:

- *"N commit(s) newer … refresh it"* — upstream moved ahead. Refresh.
- *"N commit(s) OLDER than the pin … would downgrade"* — upstream moved the
  tag **backwards** onto an older commit. **Do not refresh.** This is real:
  `ublue-os/remove-unwanted-software` is pinned 26 commits ahead of what its
  `v8` tag now points at.
- *"diverged history"* or *"direction of the difference is unknown"* — look
  before touching.

### Advisory: the formula pin

`Formula points at v0.9.0 but the tool's VERSION is 0.9.1` has two causes, and
the check does not know which. See whether the release exists:

```bash
gh release view v0.9.1
```

If it answers `release not found`, the version bump is merged and the release
is not cut yet. Nothing is broken, and the command in the message cannot work
before the tag exists. The advisory clears once
[the release is cut](#cutting-a-release) and its formula pull request is
merged.

If the release is there, the formula never followed it: the automation did not
run, or ran and failed. Homebrew users are stuck on the older version until
this is fixed; they will not pick it up on their own. Fix with:

```bash
gh workflow run update-homebrew-formula.yml -f tag=v0.9.1
```

then open the pull request from the link in its summary or reminder issue, and
merge it once `test` passes.

### Failure: the released wrapper is not `contrib/aib`

```
The `aib` attached to release v0.9.5 is not the contrib/aib on this checkout:
release sha256 b9e97913…, checkout d1d00369…
```

means `contrib/aib` changed on `main` and no release followed, so everyone
running the recommended install is getting the older wrapper while the docs
describe the newer one. This is the failure the [release
step](#cutting-a-release) warns about, and the mirror image of the formula
advisory: there a release was cut and a channel did not follow; here the
channel is release-bound and the release was never cut. A failure rather than
an advisory because nothing outside the repo moved, every new install is
affected for as long as it lasts, and the fix is entirely yours — cut a
release. Being unable to reach the API stays an advisory, like every other
network check.

`Release v0.9.6 … carries no aib asset` (or no `aib.sha256`), `The
aib.sha256 attached to release v0.9.6 does not record a sha256 for a file
named aib`, `The aib.sha256 attached to release v0.9.6 records …, but the aib
beside it hashes to …`, and `The aib.sha256 … also lists contrib/aib` are the
other shape: the
release exists but the install cannot complete from it — the URL 404s, or
`sha256sum -c` rejects the pair, which it does when any one line of the
checksum names another file or another digest — because `publish-wrapper.yml`
never ran for the tag, or one asset was replaced by hand.
The finding says which repair applies, and it depends on the tag. The
workflow's dispatch fallback checks out the tag it is given and attaches
*that* tag's `contrib/aib`, so it is the fix only while the tag's wrapper is
still the one on `main`:

```bash
gh workflow run publish-wrapper.yml -f tag=v0.9.6
```

When `contrib/aib` has changed since the tag, the finding says so and names
the digests: a dispatch would attach an outdated wrapper and next week's audit
would report the mismatch above instead. Cut a release.

To check by hand, from a checkout of `main`:

```bash
curl -fsSL https://github.com/Danathar/atomic-image-builder/releases/latest/download/aib | sha256sum
curl -fsSL https://github.com/Danathar/atomic-image-builder/releases/latest/download/aib.sha256
sha256sum contrib/aib
```

---

## Refreshing action pins

Generated repos ship `.github/dependabot.yml`, so a stale pin here becomes a
Dependabot PR in someone's brand-new repo within a minute of creating it.

Verify the direction of travel **before** changing anything:

```bash
gh api "repos/<owner>/<repo>/compare/<pinned-sha>...<tag-or-branch>" \
  --jq '"status=\(.status) ahead=\(.ahead_by) behind=\(.behind_by)"'
```

`status=ahead` means the upstream ref is ahead of the pin and refreshing moves
forward. `status=behind` means refreshing is a **downgrade**.

To refresh, update the SHA in **both** places or the audit fails:

1. `ACTION_PINS` / `ACTION_REF_PINS` in `atomic_image_builder.py`
2. The workflow file under `template_snapshots/`

Leave an `ACTION_REF_PINS` entry for the old SHA pointing at the new pin, so
`pin_action_uses_line()` rewrites repos already carrying it.

---

## Traps

**Read [`maintenance_notes.txt`](../maintenance_notes.txt) before touching template
patchers or base-image detection.** It covers the operational knowledge that
doesn't fit inline as code comments: bumping `FEDORA_ATOMIC_FALLBACK_TAG` when
a Fedora release goes EOL, the exact-text/indentation sensitivity of the
workflow and `image-template.env` patchers (they silently no-op instead of
erroring when a template refresh shifts their anchors), and the
container-integration-only environment variables (`AIB_RPM_OSTREE_STATUS_FILE`,
`AIB_DISABLE_LOCAL_BUILD`). It's referenced from source comments in
`atomic_image_builder.py` and `Containerfile` but not otherwise, so it's easy
to miss.

**Never rename `TOOL_SLUG`.** It feeds `STATE_FILE` — `.atomic-image-builder.json`
— which is written into every managed repo and is how the tool recognises repos
it created. Renaming it orphans every repo the tool has ever made. The command
name is `TOOL_COMMAND`, a separate constant, and is safe to change.

**`aib` vs `aib-tool` is deliberate.** `contrib/aib` installs `aib` into
`~/.local/bin`, which normally precedes Homebrew's `bin` on `PATH`. If both
used the same name, whichever came first would silently win.

**A generated repo failing at its final push with `denied: permission_denied:
write_package`** is almost always a leftover GHCR package from an earlier repo
of the same name. Deleting a repo does not delete its packages, and the orphan
keeps the old repo's Actions access list. The tool now warns before creating
such a repo. Fix by deleting the package, or granting the new repo Write under
*Manage Actions access* — the latter only works once the repo exists.

**Container users get no `dnf5` metadata by default.** The image ends in
`dnf5 clean all`, so the first package search offers to download it. The `aib`
wrapper keeps that in a named volume; a bare `podman run --rm` repeats it.

---

## Repo settings worth knowing

- **`main` is protected** by the `protect main` ruleset: every change arrives
  as a pull request that passed `test`, with no bypass and no required
  approval. That matters, because anything landing on `main` immediately
  becomes the published image. [docs/branch-protection.md](../docs/branch-protection.md)
  explains each rule.
- **Actions cannot create pull requests** in this repo, which is why the
  formula update leaves you a link to open its pull request instead of opening
  it, and why `ai-fix.yml` gathers evidence onto an issue rather
  than proposing a fix. Issues are a separate
  setting and are not blocked — the audit's snapshot-drift tracking issue
  and the formula reminder issue depend on that, so if it ever starts reporting `could not sync`, check
  Settings → Actions → General before assuming the script broke.
- **Default workflow token permissions are read-only.** Workflows needing more
  declare it explicitly, as `publish-image.yml` and
  `update-homebrew-formula.yml` do.
- **Blank issues stay enabled** alongside the forms in
  `.github/ISSUE_TEMPLATE/`. Turning them off would not touch the audit's
  snapshot-drift issue, which is filed through the API and never sees a
  template, but it would put a form in front of every quick note you file
  yourself. `config.yml` carries that reasoning next to the setting.

---

## Before pushing

```bash
python3 -m unittest discover -s tests
python3 -m coverage run -m unittest discover -s tests && python3 -m coverage report --fail-under=90
ruff check
python3 maintenance_audit.py --skip-upstream
```

The `90` there is the gate CI enforces, and it is not typed into `ci.yml`
either: both come from `.coverage-thresholds.json`. To move the gate, edit
that file and run the suite — a doc still quoting the old number fails
`test_coverage_gate_threshold_has_one_source_of_truth` rather than sitting
there wrong.

Do **not** run `brew audit` against your real Homebrew prefix. It bootstraps
Homebrew's developer gem bundle, and on current versions the vendored `json`
gem conflicts with the built-in one in portable-ruby, breaking `brew info` and
`brew install` until the gem is removed. `ruby -c Formula/atomic-image-builder.rb`
checks syntax without side effects.

### What is deliberately not gated

- **End-to-end coverage** sits around 13% and is not gated. The wizard needs a
  TTY, so it stays low by construction. It exists as evidence for classifying
  gaps, not as a threshold.
- **Pin advisories** never fail the build, for the reason above.
