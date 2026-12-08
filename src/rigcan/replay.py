"""Differential replay: the structured text against the Python reference.

Runs every scenario in `rigcan.st` through both implementations and prints where they
disagree. Exits non zero on the first disagreement, so CI can use it as a gate.

    python -m rigcan.replay           # all scenarios
    python -m rigcan.replay --list    # scenario names and scan counts
"""
from __future__ import annotations

import argparse
import sys

from rigcan import st


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Replay the PLC scenarios against both implementations"
    )
    parser.add_argument("--list", action="store_true", help="list scenarios and exit")
    parser.add_argument(
        "--verbose", action="store_true", help="print every scenario, not only the failures"
    )
    args = parser.parse_args(argv)

    if args.list:
        for name, trace in st.SCENARIOS.items():
            print(f"{name:<48} {len(trace)} scans")
        return 0

    results = st.run_scenarios()
    failures = 0
    for name, result in results.items():
        if result.agrees:
            if args.verbose:
                print(f"AGREE  {name:<48} {result.scans} scans")
            continue
        failures += 1
        print(f"DIFFER {name:<48} {len(result.divergences)} of {result.scans} scans")
        for divergence in result.divergences[:3]:
            print(f"       {divergence.describe()}")

    total_scans = sum(result.scans for result in results.values())
    print()
    print(
        f"{len(results) - failures} of {len(results)} scenarios agree over {total_scans} scans"
    )
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
