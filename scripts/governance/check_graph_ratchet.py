"""Graph ratchet gate (SVAYAM-CHAKRA Wave 1).

Recomputes the repo self-graph counters in-memory (reusing the Wave 0
engine in ``scripts/graph/repo_self_graph.py``) and grades them against
the committed one-way baseline ``scripts/governance/graph_ratchet_baseline.json``.

Ratcheted counters (all monotone non-increasing):

- ``entangled_module_total`` — sum of member counts across all SCCs with
  more than one module. Chosen over raw SCC count because splitting one
  10-module knot into two 3-module knots is progress the raw count
  would punish.
- ``largest_scc`` — size of the biggest circular-dependency cluster.
- ``over_budget_modules`` — Rule 10 violations incl. over-ceiling
  grandfathers (as graded by the canonical check_module_budget gate).
- ``test_skip_markers`` — pytest skip/skipif markers under tests/.

Anti-loosening law: a PR cannot relax its own ceiling. When
``--baseline-ref`` is given (CI passes the merge-base), the gate reads
the baseline from BOTH that git ref and the working tree and grades
against the per-counter MINIMUM of the two. Editing the baseline upward
in a PR therefore has no effect; editing it downward (tightening) takes
effect immediately.

Tightening: ``--tighten`` rewrites the baseline file to the current
counters wherever they improved. Intended for the nightly
self-graph-refresh workflow, whose rolling bot PR is the only lane that
ships baseline changes; ratchets only tighten (GOAL_SPEC §6).

Usage:
    python3 scripts/governance/check_graph_ratchet.py            # grade
    python3 scripts/governance/check_graph_ratchet.py --baseline-ref origin/main
    python3 scripts/governance/check_graph_ratchet.py --tighten
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
BASELINE_PATH = Path("scripts/governance/graph_ratchet_baseline.json")
RATCHETED = (
    "entangled_module_total",
    "largest_scc",
    "over_budget_modules",
    "test_skip_markers",
)

sys.path.insert(0, str(REPO_ROOT / "scripts" / "graph"))
import repo_self_graph as rsg  # noqa: E402


def current_counters(root: Path) -> dict[str, int]:
    files = rsg.iter_py_files(root)
    modules: dict[str, Path] = {}
    for rel in files:
        modules.setdefault(rsg.module_name(rel), rel)
    raw_imports = {m: rsg.parse_imports(root, rel) for m, rel in modules.items()}
    edges = rsg.resolve_edges(modules, raw_imports)
    sccs = [c for c in rsg.tarjan_scc(sorted(modules), edges) if len(c) > 1]
    grandfathered = rsg.load_grandfathered(root)
    over_budget = 0
    for mod, rel in modules.items():
        lines = sum(1 for _ in (root / rel).open(encoding="utf-8", errors="replace"))
        status = rsg.budget_status(str(rel), lines, grandfathered)
        if status in ("over_budget", "grandfathered_over_ceiling"):
            over_budget += 1
    skips = sum(rsg.count_skips(root, rel) for rel in modules.values())
    return {
        "entangled_module_total": sum(len(c) for c in sccs),
        "largest_scc": max((len(c) for c in sccs), default=1),
        "over_budget_modules": over_budget,
        "test_skip_markers": skips,
    }


def load_baseline_from_ref(ref: str) -> dict[str, int] | None:
    try:
        blob = subprocess.run(
            ["git", "show", f"{ref}:{BASELINE_PATH.as_posix()}"],
            capture_output=True, text=True, check=True, cwd=REPO_ROOT,
        ).stdout
        return json.loads(blob)
    except (subprocess.CalledProcessError, json.JSONDecodeError):
        return None


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--baseline-ref", default=None,
                        help="git ref whose baseline is also binding (anti-loosening)")
    parser.add_argument("--tighten", action="store_true",
                        help="rewrite the baseline to improved current values")
    args = parser.parse_args()

    baseline_file = REPO_ROOT / BASELINE_PATH
    if not baseline_file.is_file():
        print(f"::error::graph ratchet baseline missing: {BASELINE_PATH}")
        return 1
    baseline = json.loads(baseline_file.read_text(encoding="utf-8"))

    if args.baseline_ref:
        ref_baseline = load_baseline_from_ref(args.baseline_ref)
        if ref_baseline is None:
            print(f"::notice::no baseline at {args.baseline_ref}; grading against working-tree baseline only.")
        else:
            baseline = {
                k: min(baseline.get(k, ref_baseline[k]), ref_baseline[k])
                for k in RATCHETED if k in ref_baseline or k in baseline
            }

    current = current_counters(REPO_ROOT)

    if args.tighten:
        tightened = {k: min(baseline.get(k, current[k]), current[k]) for k in RATCHETED}
        if tightened != {k: baseline.get(k) for k in RATCHETED}:
            baseline_file.write_text(
                json.dumps(tightened, indent=2, sort_keys=True) + "\n",
                encoding="utf-8",
            )
            print(f"tightened baseline -> {tightened}")
        else:
            print("baseline already tight.")
        return 0

    failures = []
    for key in RATCHETED:
        ceiling = baseline.get(key)
        value = current[key]
        if ceiling is None:
            continue
        marker = "OK " if value <= ceiling else "REGRESSION"
        print(f"{marker:>10}  {key}: current={value} ceiling={ceiling}")
        if value > ceiling:
            failures.append(key)

    if failures:
        print(
            "::error::graph ratchet regression in: " + ", ".join(failures)
            + ". These counters only move down. Untangle the new cycle / "
            "split the module / remove the skip, or decompose elsewhere to "
            "compensate. Projections: reports/self_graph/summary.md; "
            "regenerate with scripts/graph/repo_self_graph.py."
        )
        return 1
    print("graph ratchet: all counters at or below ceiling.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
