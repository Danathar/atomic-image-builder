#!/usr/bin/env python3
"""Mutation-test the lines a change touches, and report the survivors.

Line coverage says a rule ran; it does not say a test would notice the rule
breaking. A mutant is a copy of a module with one small deliberate break (a
comparison flipped, a constant changed, a loop that never iterates); when the
tests still pass against it, the rule it broke is unprotected. This script
runs cosmic-ray (https://github.com/sixty-north/cosmic-ray) over only the
lines a change touches in the modules listed in TARGETS, runs only the test
files that exercise each one, and prints a Markdown report of every surviving
mutant the ledger in .mutation-survivors.json has not already accepted.

Each module's tests first run with no mutant. When they already fail, every
mutant would look noticed, so the report says so and gives no result for it.

It mutates the files in place, one mutant at a time, and cosmic-ray restores
each file afterwards. Run it in a checkout you are not editing.

--budget-minutes bounds the whole run, so a large change still gets a report
before the CI job's own limit: when it runs out, cosmic-ray and its test
processes are stopped, the module's text is put back, and the report says what
was not run. 0 means no limit.

Exit status: 0 when every mutant ran and no unaccepted one survives, 1 when one
survives, the budget ran out first or a module's tests fail without a mutant, 2
when cosmic-ray itself fails.
"""

import argparse
import ast
import contextlib
import json
import os
import re
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent
LEDGER = ROOT / ".mutation-survivors.json"

# Each module this script can mutate, and the test modules (under tests/,
# imported the way `unittest discover -s tests` imports them) that exercise
# it. A root module's list is every test file that imports it; the hook is
# loaded by path, so its list is the two files that drive it.
# tests/test_mutation_check.py derives both from the repository and fails
# when this table falls behind.
TARGETS = {
    ".claude/hooks/gate_git_diff.py": ("test_git_diff_gate", "test_gate_refusal_corpus"),
    "atomic_image_builder.py": (
        "test_architecture_doc",
        "test_atomic_image_builder",
        "test_brew_login_fragments",
        "test_brew_setup_staging",
        "test_homebrew_formula",
        "test_homebrew_release_workflow",
        "test_issue_templates",
        "test_maintainer_audit_sections_doc",
        "test_maintenance_audit",
        "test_roadmap_doc",
        "test_using_doc",
        "test_variant_boot_test",
        "test_workflow_dependencies",
        "test_workflow_spelling",
    ),
    "coverage_badge.py": ("test_ci_coverage_workflow", "test_coverage_badge", "test_metrics_doc", "test_strategy_doc"),
    "format_markdown_tables.py": ("test_architecture_doc", "test_atomic_image_builder", "test_format_markdown_tables"),
    "homebrew_formula.py": (
        "test_homebrew_formula",
        "test_homebrew_release_workflow",
        "test_maintainer_audit_sections_doc",
        "test_network_error_contract",
    ),
    "maintenance_audit.py": (
        "test_architecture_doc",
        "test_correction_memory",
        "test_maintainer_audit_sections_doc",
        "test_maintainer_snapshot_drift_doc",
        "test_maintenance_audit",
        "test_network_error_contract",
        "test_security_ai_doc",
        "test_snapshot_drift_issue",
    ),
    "mutation_check.py": ("test_mutation_check",),
    "snapshot_drift_issue.py": ("test_maintainer_snapshot_drift_doc", "test_snapshot_drift_issue"),
    "variant_boot_test.py": ("test_variant_boot_test",),
}

# cosmic-ray's core operators replace each binary operator with every other
# one and each comparison with every other one. Most of those replacements
# raise on the first call and say nothing a single swap would not, while
# multiplying the run time by ten. Keep one swap per binary operator and the
# boundary and negation swaps per comparison; skip every other one.
KEPT_SWAPS = {
    "ReplaceBinaryOperator": {
        "Add_Sub", "Sub_Add", "Mul_Div", "Div_Mul", "FloorDiv_Div", "Mod_FloorDiv",
        "Pow_Mul", "LShift_RShift", "RShift_LShift", "BitOr_BitAnd", "BitAnd_BitOr",
        "BitXor_BitOr",
    },
    "ReplaceComparisonOperator": {
        "Eq_NotEq", "NotEq_Eq", "Lt_LtE", "Lt_GtE", "LtE_Lt", "LtE_Gt", "Gt_GtE",
        "Gt_LtE", "GtE_Gt", "GtE_Lt", "Is_IsNot", "IsNot_Is", "In_NotIn", "NotIn_In",
    },
}

TIMEOUT_SECONDS = 120.0
# Under the mutation job's 60 minutes in ci.yml, leaving time for its setup.
BUDGET_MINUTES = 50.0
COSMIC_RAY = (sys.executable, "-m", "cosmic_ray.cli")
HUNK = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@")


class TestsAlreadyFail(Exception):
    """A module's tests fail with no mutant in place, so they cannot judge one."""


def kept_operator(name: str) -> bool:
    """Whether a mutation by the cosmic-ray operator `name` is worth running."""
    family, _, swap = name.removeprefix("core/").partition("_")
    return family not in KEPT_SWAPS or swap in KEPT_SWAPS[family]


def changed_lines(diff: str) -> set[int]:
    """The new-side line numbers a `git diff -U0` of one file adds or changes."""
    lines = set()
    for line in diff.splitlines():
        match = HUNK.match(line)
        if match:
            start = int(match.group(1))
            count = 1 if match.group(2) is None else int(match.group(2))
            lines.update(range(start, start + count))
    return lines


def annotation_spans(source: str) -> list[tuple[tuple[int, int], tuple[int, int]]]:
    """The (start, end) positions of every type annotation in `source`.

    A mutant inside an annotation is equivalent under `from __future__ import
    annotations`, which every module here uses: the annotation is never
    evaluated. Without that import it fails at import time, which every test
    run notices, so skipping it there loses nothing either.
    """
    spans = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            annotations = [node.returns]
        elif isinstance(node, ast.arg):
            annotations = [node.annotation]
        elif isinstance(node, ast.AnnAssign):
            annotations = [node.annotation]
        else:
            continue
        spans.extend(
            ((a.lineno, a.col_offset), (a.end_lineno, a.end_col_offset)) for a in annotations if a is not None
        )
    return spans


def worth_running(mutation, lines: set[int], spans) -> bool:
    """Whether one cosmic-ray mutation touches a changed line and can matter."""
    start, end = tuple(mutation.start_pos), tuple(mutation.end_pos)
    return (
        kept_operator(mutation.operator_name)
        and not lines.isdisjoint(range(start[0], end[0] + 1))
        and not any(low <= start and end <= high for low, high in spans)
    )


def skip_unwanted(session: Path, lines: set[int], spans) -> None:
    """Mark every pending mutant that is not worth running as skipped."""
    from cosmic_ray.work_db import WorkDB, use_db
    from cosmic_ray.work_item import WorkerOutcome, WorkResult

    with use_db(str(session), WorkDB.Mode.open) as work_db:
        skipped = [
            item.job_id
            for item in work_db.pending_work_items
            if not all(worth_running(m, lines, spans) for m in item.mutations)
        ]
        if skipped:
            work_db.set_multiple_results(
                skipped, WorkResult(output="not worth running", worker_outcome=WorkerOutcome.SKIPPED)
            )


def config_text(target: str, tests: tuple[str, ...]) -> str:
    """A cosmic-ray config that mutates `target` and runs `tests` against it."""
    command = ["env", "PYTHONPATH=tests", sys.executable, "-m", "unittest", "-f", *tests]
    return "\n".join(
        [
            "[cosmic-ray]",
            f"module-path = {json.dumps(target)}",
            f"timeout = {TIMEOUT_SECONDS}",
            "excluded-modules = []",
            f"test-command = {json.dumps(' '.join(command))}",
            "",
            "[cosmic-ray.distributor]",
            'name = "local"',
            "",
        ]
    )


def load_ledger(path: Path) -> set[tuple[str, str, str, str | None]]:
    """The (module, operator, stripped source line, function) keys a maintainer
    accepted. The function is None for an entry that does not name one."""
    data = json.loads(path.read_text(encoding="utf-8"))
    return {
        (entry["module"], entry["operator"], entry["line"], entry.get("function")) for entry in data["accepted"]
    }


def is_accepted(survivor: dict, accepted) -> bool:
    """Whether a ledger key covers `survivor`: one that names its function, or
    one that names no function at all."""
    site = (survivor["module"], survivor["operator"], survivor["line"])
    return (*site, None) in accepted or (*site, survivor["function"]) in accepted


def enclosing_function(tree: ast.AST, line_number: int) -> str | None:
    """The name of the innermost function holding a line, or None outside one."""
    holding = [
        node
        for node in ast.walk(tree)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        and node.lineno <= line_number <= node.end_lineno
    ]
    return max(holding, key=lambda node: node.lineno).name if holding else None


def survivors(dump: str, root: Path) -> list[dict]:
    """Each surviving mutant in `cosmic-ray dump` output, keyed for the ledger."""
    found = []
    sources = {}
    for row in dump.splitlines():
        item, result = json.loads(row)
        if not result or result["test_outcome"] != "survived":
            continue
        for mutation in item["mutations"]:
            module = mutation["module_path"]
            if module not in sources:
                source = (root / module).read_text(encoding="utf-8")
                sources[module] = (source.splitlines(), ast.parse(source))
            lines, tree = sources[module]
            line_number = mutation["start_pos"][0]
            found.append(
                {
                    "module": module,
                    "line_number": line_number,
                    "operator": mutation["operator_name"],
                    "line": lines[line_number - 1].strip(),
                    "function": enclosing_function(tree, line_number),
                }
            )
    return found


def outcomes(dump: str) -> dict[str, int]:
    """How many mutants were killed, survived, timed out, or were skipped."""
    counts = {}
    for row in dump.splitlines():
        _, result = json.loads(row)
        if result is None:
            outcome = "not run"
        elif result["worker_outcome"] == "normal":
            outcome = result["test_outcome"]
        else:
            outcome = result["worker_outcome"]
        counts[outcome] = counts.get(outcome, 0) + 1
    return counts


def not_run(results: dict[str, tuple[dict[str, int], list[dict]]]) -> int:
    """How many mutants the time budget left without a result."""
    return sum(counts.get("not run", 0) for counts, _ in results.values())


def report(
    results: dict[str, tuple[dict[str, int], list[dict]]],
    accepted,
    unstarted: list[str] | tuple[str, ...] = (),
    budget_minutes: float = BUDGET_MINUTES,
    failing: list[str] | tuple[str, ...] = (),
) -> tuple[str, int]:
    """Markdown for every changed target, and how many survivors are new."""
    out = ["## Mutation check", ""]
    if not results and not unstarted and not failing:
        out.append("No module in the mutation table changed.")
        return "\n".join(out) + "\n", 0
    new = []
    for target, (counts, found) in results.items():
        summary = ", ".join(f"{counts[k]} {k}" for k in sorted(counts) if k != "skipped")
        out.append(f"- `{target}`: {summary or 'no mutant on a changed line'}")
        new.extend(s for s in found if not is_accepted(s, accepted))
    out.extend(f"- `{target}`: not started" for target in unstarted)
    out.extend(
        f"- `{target}`: **not checked.** Its tests fail, or run past {TIMEOUT_SECONDS:g} seconds, without a mutant, "
        f"so they cannot judge one. Make `PYTHONPATH=tests python3 -m unittest {' '.join(TARGETS[target])}` pass first."
        for target in failing
    )
    out.append("")
    missed = not_run(results)
    incomplete = bool(missed or unstarted)
    if incomplete:
        modules = ", ".join(f"`{target}`" for target in unstarted) or "none"
        out += [
            f"**Incomplete run:** the {budget_minutes:g}-minute time budget ran out. "
            f"Mutants not run: {missed}. Modules not started: {modules}.",
            "",
        ]
    if not new:
        if results:
            scope = " among the mutants that ran" if incomplete or failing else ""
            out.append(f"No surviving mutant outside the ledger{scope}.")
        return "\n".join(out) + "\n", 0
    out += [
        f"{len(new)} surviving mutant(s) are not in `.mutation-survivors.json`. "
        "Add a test that fails against each one, or add it to the ledger with the reason it cannot matter.",
        "",
        "| Where | Operator | Line |",
        "|---|---|---|",
    ]
    for s in new:
        line = s["line"].replace("|", "\\|")
        out.append(f"| `{s['module']}:{s['line_number']}` | `{s['operator']}` | {code_span(line)} |")
    return "\n".join(out) + "\n", len(new)


def code_span(text: str) -> str:
    """`text` as one Markdown code span, whatever backticks it holds.

    A survivor's line is source, and this repository's sources quote names in
    backticks all through their messages; inside a single-backtick span the
    first one ends it and the cell renders as broken code. CommonMark closes
    a span only on a backtick run as long as the one that opened it, so the
    fence is one longer than the longest run inside, and a line that starts
    or ends with a backtick is padded with a space, which the renderer strips.
    """
    longest = max((len(run) for run in re.findall(r"`+", text)), default=0)
    fence = "`" * (longest + 1)
    padded = f" {text} " if text.startswith("`") or text.endswith("`") else text
    return f"{fence}{padded}{fence}"


def git(*args: str) -> str:
    return subprocess.run(["git", "-C", str(ROOT), *args], check=True, capture_output=True, text=True).stdout


def cosmic_ray(*args: str) -> str:
    return subprocess.run([*COSMIC_RAY, *args], check=True, capture_output=True, text=True).stdout


def descendants(listing: str, root: int) -> list[int]:
    """`root` and every process below it, from `ps -o pid= -o ppid=` output."""
    children = {}
    for line in listing.splitlines():
        pid, parent = map(int, line.split())
        children.setdefault(parent, []).append(pid)
    found = [root]
    for pid in found:
        found.extend(children.get(pid, []))
    return found


def send(pid: int, signum: int) -> None:
    """Signal `pid`, and the process group it leads if it leads one."""
    for kill in (os.killpg, os.kill):
        # No such group, or (macOS) one holding only zombies.
        with contextlib.suppress(OSError):
            kill(pid, signum)


def stop_tree(root: int) -> None:
    """Kill `root`, a process this script started, and everything below it.

    cosmic-ray starts each test command in a session of its own, so killing
    cosmic-ray's group alone would leave the tests running. Every process is
    paused before any is killed: a killed parent's children are reparented and
    can no longer be found, and a running one can start more.
    """
    paused = set()
    send(root, signal.SIGSTOP)
    try:
        while True:
            listing = subprocess.run(
                ["ps", "-A", "-o", "pid=", "-o", "ppid="], check=True, capture_output=True, text=True
            ).stdout
            found = set(descendants(listing, root)) - paused
            if not found:
                break
            for pid in found:
                send(pid, signal.SIGSTOP)
            paused |= found
    finally:
        # The root too, so a failed listing cannot leave it paused for ever.
        for pid in paused | {root}:
            send(pid, signal.SIGKILL)


def exit_on_signal(signum, _frame) -> None:
    raise SystemExit(128 + signum)


def run_until(command: list[str], deadline: float | None) -> None:
    """Run `command`, stopping it and its children at `deadline` (a
    time.monotonic() value). None means no deadline."""
    # In a session of its own, the command no longer gets the signals sent to
    # this script's group, so turn them into an exit that stops it.
    previous = {
        signum: signal.signal(signum, exit_on_signal)
        for signum in (signal.SIGTERM, signal.SIGHUP)
        if signal.getsignal(signum) == signal.SIG_DFL
    }
    try:
        with subprocess.Popen(
            command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, start_new_session=True
        ) as process:
            try:
                timeout = None if deadline is None else max(0.0, deadline - time.monotonic())
                stdout, stderr = process.communicate(timeout=timeout)
            except subprocess.TimeoutExpired:
                return
            finally:
                if process.poll() is None:
                    stop_tree(process.pid)
    finally:
        for signum, handler in previous.items():
            signal.signal(signum, handler)
    if process.returncode:
        raise subprocess.CalledProcessError(process.returncode, command, stdout, stderr)


def check(
    target: str, base: str, workdir: Path, deadline: float | None = None
) -> tuple[dict[str, int], list[dict]]:
    """Mutate the lines of `target` that differ from `base`; return the outcome.

    Mutants still pending at `deadline` are counted as "not run". Raises
    TestsAlreadyFail when the tests fail before anything is mutated.
    """
    config = workdir / (target.replace("/", "_") + ".toml")
    session = config.with_suffix(".sqlite")
    config.write_text(config_text(target, TARGETS[target]), encoding="utf-8")
    cosmic_ray("init", str(config), str(session))
    lines = changed_lines(git("diff", "-U0", base, "--", target))
    module = ROOT / target
    skip_unwanted(session, lines, annotation_spans(module.read_text(encoding="utf-8")))
    # cosmic-ray counts any failing test run as a killed mutant, so tests that
    # already fail would report every mutant killed and the module clean.
    try:
        run_until([*COSMIC_RAY, "baseline", str(config)], deadline)
    except subprocess.CalledProcessError as error:
        raise TestsAlreadyFail(f"{error.stdout}{error.stderr}") from error
    original = module.read_bytes()
    try:
        run_until([*COSMIC_RAY, "exec", str(config), str(session)], deadline)
    finally:
        # A stopped cosmic-ray never puts its mutant back.
        if module.read_bytes() != original:
            module.write_bytes(original)
    dump = cosmic_ray("dump", str(session))
    return outcomes(dump), survivors(dump, ROOT)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--base", required=True, help="the git revision the change is compared against")
    parser.add_argument("--ledger", type=Path, default=LEDGER, help="the accepted-survivor ledger")
    parser.add_argument(
        "--budget-minutes",
        type=float,
        default=BUDGET_MINUTES,
        help="time limit for the whole run; 0 means none (default: %(default)g)",
    )
    args = parser.parse_args(argv)
    if not args.budget_minutes >= 0:
        parser.error("--budget-minutes must be 0 or more")
    deadline = time.monotonic() + args.budget_minutes * 60 if args.budget_minutes else None

    accepted = load_ledger(args.ledger)
    # --diff-filter=d leaves out a module the change deleted or renamed away: it no longer exists to mutate.
    changed = set(git("diff", "--name-only", "--diff-filter=d", args.base, "--", *TARGETS).splitlines())
    results = {}
    unstarted = []
    failing = []
    os.chdir(ROOT)
    try:
        with tempfile.TemporaryDirectory() as workdir:
            for target in sorted(changed & TARGETS.keys()):
                if deadline is not None and time.monotonic() >= deadline:
                    unstarted.append(target)
                    continue
                try:
                    results[target] = check(target, args.base, Path(workdir), deadline)
                except TestsAlreadyFail as error:
                    print(f"mutation check: the tests of {target} fail without a mutant\n{error}", file=sys.stderr)
                    failing.append(target)
    except subprocess.CalledProcessError as error:
        print(f"mutation check failed: {' '.join(error.cmd)}\n{error.stderr}", file=sys.stderr)
        return 2
    text, new = report(results, accepted, unstarted, args.budget_minutes, failing)
    print(text, end="")
    return 1 if new or unstarted or failing or not_run(results) else 0


if __name__ == "__main__":
    sys.exit(main())
