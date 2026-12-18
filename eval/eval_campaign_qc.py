"""Evaluate check_campaign against the expected labels stored in the data generator.

Usage:  python eval/eval_campaign_qc.py   (run python data/generate_data.py first)

Caveat: the labels and the rules were written by the same person, so this is a
regression check (did a code change break a rule?), not a measure of real-world
accuracy. All numbers printed are measured on this run.
"""

import statistics
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))  # allow `python eval/...`

from app.tools import check_campaign  # noqa: E402
from data.generate_data import EXPECTED_CAMPAIGN_VIOLATIONS  # noqa: E402


def main() -> int:
    correct = 0
    timings_ms = []
    for cid, expected in EXPECTED_CAMPAIGN_VIOLATIONS.items():
        started = time.perf_counter()
        result = check_campaign(cid)
        timings_ms.append((time.perf_counter() - started) * 1000)

        got = sorted(v["code"] for v in result.get("violations", [])) if "error" not in result else ["<error>"]
        ok = got == expected
        correct += ok
        print(f"{cid}  {'OK  ' if ok else 'FAIL'}  expected={expected or '[]'}  got={got or '[]'}")

    total = len(EXPECTED_CAMPAIGN_VIOLATIONS)
    print("-" * 60)
    print(f"{correct}/{total} correct")
    print(f"Average run time: {statistics.mean(timings_ms):.2f} ms per campaign "
          f"(median {statistics.median(timings_ms):.2f} ms, includes reading the CSVs)")
    return 0 if correct == total else 1


if __name__ == "__main__":
    sys.exit(main())
