# Roadmap

This is a living summary of where the project stands and the gaps its own
docs already name, not a commitment list. It exists so contributors and
adopters have one place to see direction instead of piecing it together from
issues and the README.

## Current state

- **0.14, beta.** The README says outright: "not fully tested. Review the
  changes it makes before applying them." Leaving beta is the top-level
  milestone everything else sits under. **The beta-exit bar (decided
  2026-10-01, #578):** three consecutive tagged releases with no
  scan/carry/build regression reported against either build method, the
  coverage gate holding at or above its current threshold across those
  releases, and zero open correctness issues against the five-stage runtime
  at the time of the third release. **What counts as a regression (#751,
  decided 2026-10-16):** a scan, carry or build behavior that worked in an
  earlier tagged release and broke in this one. A bug reported later against
  behavior that broke in an earlier release is that earlier release's
  regression. A scan, carry or build bug that no earlier release handled
  correctly, or that sits in behavior no earlier release had, is latent: it is
  listed against the release it was reported in, but it does not reset the
  count.
- Supported bases: Universal Blue (Bazzite, Aurora, Bluefin and their
  variants) and Fedora Atomic (Silverblue, Kinoite, Sway, Budgie, COSMIC).
- Two build methods: Containerfile (from `ublue-os/image-template`) and
  BlueBuild (from `blue-build/template`).

## Gaps the README already states

These are pulled directly from the "What it does not do" section — they are
scope boundaries the maintainer chose, not necessarily things that must
change, but they are the concrete candidates for "what's next" when someone
asks:

- **Advanced BlueBuild modules beyond the guided wizard are out of scope.**
  This is a decision, not a TODO (#468): the wizard only offers choices that
  produce the same image under either build method, and keeping the two
  methods symmetric matters more during beta than reaching further into
  BlueBuild's module system. Adding a module by hand means editing the
  generated recipe, which the tool rewrites on every update, so a repo edited
  that way should no longer be updated with the tool.
- **Repos not created by the tool are never adopted.** A repo without
  `.atomic-image-builder.json` stays untouched, by design — worth restating
  here since it shapes what "supporting an existing repo" can ever mean for
  this project.

## Near-term priorities

1. **Beta exit criteria: decided.** The bar is recorded under "Current state"
   above (#578). What's left is meeting it: three regression-free releases in
   a row, with the coverage gate holding and no open five-stage correctness
   issues when the third one ships. Each release's result is recorded under
   "Beta-exit progress" below (#620).

## Beta-exit progress

How close the project is to the bar under "Current state", one row per
tagged release. Only releases tagged after the bar was decided on 2026-10-01
count. v0.10.0 (2026-09-21) came before it, so it does not.

**Clean releases in a row: 0 of 3.**

| Release | Date       | Containerfile regressions | BlueBuild regressions | Latent bugs found                                                                                       | Unit coverage | Open five-stage correctness issues | Counts |
| ------- | ---------- | ------------------------- | --------------------- | ------------------------------------------------------------------------------------------------------- | ------------- | ---------------------------------- | ------ |
| v0.11.0 | 2026-10-05 | #695, #697, #1095         | #1095                 | #696, #698, #699, #700, #701, #702, #703, #704, #706                                                    | 99%           | 0                                  | no     |
| v0.12.0 | 2026-10-16 | #817                      | none                  | #810                                                                                                    | 99%           | 0                                  | no     |
| v0.13.0 | 2026-11-17 | none                      | none                  | none                                                                                                    | 99%           | 0                                  | yes    |
| v0.14.0 | 2026-12-25 | #1103, #1122              | #1103, #1119, #1122   | #1088, #1089, #1090, #1094, #1095, #1096, #1098, #1099, #1101, #1102, #1104, #1105, #1107, #1110, #1111 | 99%           | 0                                  | no     |

v0.11.0 was first recorded as clean. The audit of 2026-10-10 then found two
bugs that v0.10.0 did not have, both in the update that rewrites an older
repo's signing steps. #695: a signing key set at an unusual indent was removed
without the safety check, so the image was built unsigned. #697: a step
written as a bare dash came out with two "if" keys, which GitHub rejects. The
other nine already behave the same at v0.10.0, so none is a v0.11.0
regression. They are listed as latent here. Tracing one further back could
only make it a regression of a release older than this table, so it cannot
change any *Counts*.

Part of #1095, reported in December, is a v0.11.0 regression too. An update puts
an older action version back in place of a newer one the owner accepted. Every
release did that to a plain action line, so that part is latent. v0.11.0 began
to do it to a line whose value is in quotes, which v0.10.0 left alone. Both
build methods are affected. The row already said "no", so no count changes.

v0.12.0 was also first recorded as clean, on its release day. Two scan and
update bugs were reported against it afterwards, each through the pull request
that fixed it. #817 is a regression: v0.12.0 (#723) made a regenerated
Containerfile copy the folder of extra system files, but left that folder
empty, and git does not commit an empty folder. A repo old enough to have no
such folder then failed its build after losing its Containerfile and running
Update. At v0.11.0 the same repo got a Containerfile that built. #810, which describes
another person's tool-built image as one of yours, is latent: v0.10.0 already
does the same.

v0.13.0 counts as clean. No bug was open on its release day (2026-11-17), and
the tagged commit's unit coverage of 99% meets the gate. The latent bugs listed
for v0.14.0 are in v0.13.0 as well, but v0.13.0 did not introduce any of them.

v0.14.0 is not clean. #1103, #1119 and #1122 have one cause. The tool takes the
Fedora release it recommends from the system it runs on, and under the aib wrapper that
is the container. v0.14.0 moved the container from Fedora 44 to 45 (#1013). With
v0.13.0, a Fedora Atomic 44 system scanned through aib kept release 44. With
v0.14.0, pressing Enter at the same questions gives an image of release 45. The
tool's own code for this did not change, so a comparison of that file alone does
not show it. Homebrew installs run on the user's own system and were not affected.

The other 15 bugs in the row were reported on the release day too, and none
worked in v0.13.0. All 18 were fixed on the main branch that same day. Bugs reported then
that are outside scan, carry and build, such as sign-in, screen messages and key
rotation, are not listed.

After each tagged release, add a row and
update the count above. [docs/strategy.md](docs/strategy.md) has the command
that reads each column:

- **Release** and **Date**: the tag and the day it was published.
- **Containerfile regressions** and **BlueBuild regressions**: the issue
  numbers of any scan, carry or build regression, as "Current state" defines
  it, that hit that build method in this release, or "none". A regression
  goes in the row of the release that broke the behavior. If one is reported
  later against a release already in the table, add it to that row.
- **Latent bugs found**: the issue numbers of the scan, carry or build bugs
  reported against this release that are not regressions, for either build
  method, or "none". They are listed so a reader of "N of 3" can see what
  was found in the same window. If one is reported later against a release
  already in the table, add it to that row.
- **Unit coverage**: the unit coverage percentage at the tagged commit, from
  the history described in docs/metrics.md. The gate it has to meet is the
  unit threshold in .coverage-thresholds.json, the same one CI enforces.
- **Open five-stage correctness issues**: how many open bug issues there are
  against the five-stage runtime on the release date.
- **Counts**: "yes" when both regression columns say "none" and unit coverage
  is at or above the gate, otherwise "no". Latent bugs do not change it.

The count above is the number of "yes" rows at the bottom of the table, in a
row. A "no" sets it back to 0. The bar is met when that count reaches three
and the newest of those three releases has 0 open five-stage correctness
issues. Mark this section "met" then, not before.

## Longer-term / open questions

- **Homebrew distribution beyond the custom tap (#482).** The README's
  fastest install path is a personal Homebrew tap (danathar/aib), not
  homebrew-core. That's the right fit for beta software; homebrew-core has
  its own bar (stability, notability) this project doesn't clear yet. This
  entry just records that homebrew-core submission is a candidate milestone
  for *after* the beta-exit criteria above are met, not a decision to pursue
  it now or a gap to close today.
- **A ujust recipe as a discovery channel (#486).** Bazzite, Bluefin, and
  Aurora — the same bases the README already leans on for shipping Homebrew —
  also expose a ujust menu as their built-in way for users to find guided
  recipes. Nothing here is listed there, so someone on exactly the bases this
  tool targets still has to already know the project exists before the
  Homebrew quick-start helps them. This entry records a ujust recipe
  submission (e.g. via the ublue-os/bling repo or an image's own
  custom-recipes convention) as a candidate post-beta-exit discovery
  channel — not a decision to pursue it now.

The last two entries here were closed: whether advanced BlueBuild module
support belongs in the guided wizard was decided in #468 and is recorded
under the gaps above, and BlueBuild local test builds reached parity with
the Containerfile path in #463, so that gap is gone from the README.

---

This document tracks what the project's own README and issues already say
about direction; it does not add new commitments on the maintainer's behalf.
Update it as priorities shift — it should stay accurate, not aspirational.
